"""Desktop/terminal entry point; the stock codex executable stays untouched."""
import json
import os
from pathlib import Path
import subprocess
import sys

def main():
    installation=Path.home()/".local/share/codex-agy"
    settings=json.loads((installation/"installation.json").read_text())
    release=(installation/"current").resolve(strict=True)
    manifest=json.loads((release/"manifest.json").read_text())
    commands={"--agy-status":"status","--agy-rollback":"rollback","--agy-activate":"activate"}
    if len(sys.argv)==2 and sys.argv[1] in commands:
        import runpy
        sys.argv=[str(release/"manage.py"),commands[sys.argv[1]]]
        runpy.run_path(str(release/"manage.py"),run_name="__main__")
        return
    if sys.argv[1:]==["--agy-version"]:
        print(json.dumps({"buildId":manifest["buildId"],"upstream":manifest["upstream"]}));return
    actual=subprocess.check_output([settings["stockCli"],"--version"],text=True,timeout=10).strip()
    expected=manifest["upstream"]["tag"].removeprefix("rust-v")
    if actual!="codex-cli "+expected:
        raise SystemExit("Codex was updated. The AGY host is pinned to a different version. Update and rebuild the fork or run manage.py rollback to restore the bundled host.")
    state=installation/"state"
    if sys.argv[1:]==["--serve"]:
        if settings.get("desktopActivated"):
            subprocess.run(["launchctl","setenv","CODEX_CLI_PATH",str(Path.home()/".local/bin/codex-agy")],check=True)
            # Reestablish the dedicated executor setting at login only after
            # activation took ownership, without replacing a user's later edit.
            executor=settings.get("managedExecutorCli")
            if executor:
                key="CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH"
                current=subprocess.run(["launchctl","getenv",key],capture_output=True,text=True).stdout.strip()
                if not current or current==executor:
                    subprocess.run(["launchctl","setenv",key,executor],check=True)
        sys.path.insert(0,str(release/"lib"))
        import asyncio
        from codex_agy.service import serve
        asyncio.run(serve(state,[settings["agy"],"acp","--stdio"],native_cli=settings["stockCli"]))
        return
    env=dict(os.environ,CODEX_AGY_SOCKET=str(state/"bridge.sock"),CODEX_AGY_CATALOG=str(state/"catalog.json"),
             CODEX_AGY_LAUNCHER=str(Path.home()/".local/bin/codex-agy"))
    os.execve(release/"bin/codex",[str(release/"bin/codex"),*sys.argv[1:]],env)

if __name__=="__main__":main()
