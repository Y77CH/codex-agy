"""Versioned install, explicit desktop activation, and rollback for the local host."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
INSTALL_ROOT=Path.home()/".local/share/codex-agy"
LABEL="local.codex-agy.bridge"
PLIST=Path.home()/"Library/LaunchAgents"/(LABEL+".plist")
DEFAULT_STOCK="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
EXECUTOR_OVERRIDE="CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH"

def run(*args,check=True):
    return subprocess.run(args,capture_output=True,text=True,check=check)

def rpc(method,params=None,timeout=40):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(timeout);client.connect(str(INSTALL_ROOT/"state/bridge.sock"))
        client.sendall((json.dumps({"protocol":1,"id":1,"method":method,"params":params or {}})+"\n").encode())
        reply=json.loads(client.makefile("rb").readline(16*1024*1024))
        if "error" in reply:raise RuntimeError(reply["error"])
        return reply["result"]

def write_json(path,value):
    temp=path.with_suffix(".tmp")
    temp.write_text(json.dumps(value,indent=2)+"\n");temp.chmod(0o600);os.replace(temp,path)

def settings():return json.loads((INSTALL_ROOT/"installation.json").read_text())

def validate_release(release):
    manifest=json.loads((release/"manifest.json").read_text())
    if not {"bin/codex","bin/codex-code-mode-host","launcher.py","lib/codex_agy/service.py","upstream.lock.json"}<=manifest["files"].keys():
        raise RuntimeError("Incomplete release manifest")
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+",manifest["buildId"]):raise RuntimeError("Invalid build identity")
    for name,expected in manifest["files"].items():
        path=(release/name).resolve(strict=True)
        if not path.is_relative_to(release.resolve()):raise RuntimeError("Release manifest escaped its directory")
        if hashlib.sha256(path.read_bytes()).hexdigest()!=expected:raise RuntimeError(f"Release checksum mismatch: {name}")
    return manifest

def ensure_idle():
    # SQLite is read-only here; only the service owns state mutations.
    import sqlite3
    db=INSTALL_ROOT/"state/bridge.sqlite"
    if db.exists():
        with sqlite3.connect(f"file:{db}?mode=ro",uri=True) as conn:
            active=conn.execute("SELECT id,status FROM turns WHERE status NOT IN ('completed','failed','interrupted')").fetchall()
            if active:raise RuntimeError(f"AGY work must settle before installation or rollback: {active}")

def install(args):
    release=args.release.resolve(strict=True)
    manifest=validate_release(release)
    stock=str(args.stock_cli.resolve(strict=True))
    if "codex-cli "+manifest["upstream"]["tag"].removeprefix("rust-v")!=run(stock,"--version").stdout.strip():
        raise RuntimeError("Release does not match the installed stock CLI")
    agy=str(args.agy.resolve(strict=True))
    bin_dir=Path.home()/".local/bin"
    wrapper=bin_dir/"codex-agy"
    marker="# Managed by codex-agy"
    if wrapper.exists() and marker not in wrapper.read_text():raise RuntimeError("An unmanaged codex-agy executable already exists")
    INSTALL_ROOT.mkdir(parents=True,exist_ok=True,mode=0o700);INSTALL_ROOT.chmod(0o700)
    ensure_idle()
    target=INSTALL_ROOT/"releases"/manifest["buildId"]
    if target.exists():validate_release(target)
    if not target.exists():
        target.parent.mkdir(exist_ok=True)
        staging=target.with_name(target.name+".staging")
        if staging.exists():shutil.rmtree(staging)
        try:
            shutil.copytree(release,staging);validate_release(staging);staging.rename(target)
        except BaseException:
            shutil.rmtree(staging,ignore_errors=True);raise
    previous=(INSTALL_ROOT/"current").resolve() if (INSTALL_ROOT/"current").exists() else None
    saved=settings() if (INSTALL_ROOT/"installation.json").exists() else {}
    old_settings=dict(saved)
    saved.update(stockCli=stock,python=str(Path(sys.executable).resolve()),agy=agy,
                 previousRelease=str(previous) if previous else None)
    write_json(INSTALL_ROOT/"installation.json",saved)
    temporary=INSTALL_ROOT/"current.next";temporary.unlink(missing_ok=True);temporary.symlink_to(target);os.replace(temporary,INSTALL_ROOT/"current")
    bin_dir.mkdir(parents=True,exist_ok=True)
    staged_wrapper=wrapper.with_suffix(".next")
    staged_wrapper.write_text(f"#!{saved['python']}\n{marker}\nimport runpy\nrunpy.run_path({str(INSTALL_ROOT/'current/launcher.py')!r},run_name='__main__')\n")
    staged_wrapper.chmod(0o755);os.replace(staged_wrapper,wrapper)
    if old_settings.get("desktopActivated"):
        try:activate(args)
        except BaseException:
            if previous:
                temporary.unlink(missing_ok=True);temporary.symlink_to(previous);os.replace(temporary,INSTALL_ROOT/"current")
            write_json(INSTALL_ROOT/"installation.json",old_settings)
            with contextlib.suppress(Exception):activate(args)
            raise
    print(json.dumps({"installed":str(target),"launcher":str(wrapper),"desktopActivated":bool(saved.get("desktopActivated"))}))

def _activate(args):
    ensure_idle();config=settings();release=(INSTALL_ROOT/"current").resolve(strict=True);validate_release(release)
    override=run("launchctl","getenv","CODEX_CLI_PATH",check=False).stdout.strip()
    executor_override=run("launchctl","getenv",EXECUTOR_OVERRIDE,check=False).stdout.strip()
    managed=str(Path.home()/".local/bin/codex-agy")
    if override and override!=managed:raise RuntimeError("An existing unmanaged CODEX_CLI_PATH override is active; it was not overwritten")
    if executor_override and executor_override!=config["stockCli"]:raise RuntimeError("An existing unmanaged Local Work executor override is active; it was not overwritten")
    if "previousDesktopOverride" not in config:config["previousDesktopOverride"]=override
    if "previousExecutorOverride" not in config:config["previousExecutorOverride"]=executor_override
    state=INSTALL_ROOT/"state";state.mkdir(mode=0o700,exist_ok=True)
    logs=INSTALL_ROOT/"logs";logs.mkdir(mode=0o700,exist_ok=True)
    log=logs/"service.log";log.touch(mode=0o600,exist_ok=True);log.chmod(0o600)
    PLIST.parent.mkdir(parents=True,exist_ok=True)
    if PLIST.exists():
        old=plistlib.loads(PLIST.read_bytes())
        if old.get("Label")!=LABEL or str(INSTALL_ROOT) not in str(old):raise RuntimeError("Refusing to replace an unmanaged launch agent")
        run("launchctl","bootout",f"gui/{os.getuid()}",str(PLIST),check=False)
    payload={"Label":LABEL,"ProgramArguments":[config["python"],str(release/"launcher.py"),"--serve"],
        "EnvironmentVariables":{"PYTHONPATH":str(release/"lib"),"PATH":os.environ.get("PATH","/usr/bin:/bin")},
        "WorkingDirectory":str(INSTALL_ROOT),"RunAtLoad":True,"KeepAlive":True,"ThrottleInterval":10,
        "StandardOutPath":str(log),"StandardErrorPath":str(log)}
    PLIST.write_bytes(plistlib.dumps(payload));PLIST.chmod(0o600)
    run("launchctl","bootstrap",f"gui/{os.getuid()}",str(PLIST))
    for _ in range(50):
        try:
            rpc("hello");break
        except (OSError,ValueError):time.sleep(0.1)
    else:raise RuntimeError("Bridge service did not become healthy; desktop override was not changed")
    catalog=rpc("catalog",{"refresh":True},timeout=120)
    # Local Work infrastructure does not run model turns. Keep that role on the
    # app's unchanged, signed executor rather than inheriting our model host.
    run("launchctl","setenv",EXECUTOR_OVERRIDE,config["stockCli"])
    run("launchctl","setenv","CODEX_CLI_PATH",managed)
    config["managedExecutorCli"]=config["stockCli"]
    config["desktopActivated"]=True;write_json(INSTALL_ROOT/"installation.json",config)
    print(json.dumps({"desktopOverride":managed,"localWorkExecutor":config["stockCli"],"models":catalog,"restartRequired":True}))

def activate(args):
    """A failed startup restores the previous launch agent and desktop override."""
    old_plist=PLIST.read_bytes() if PLIST.exists() else None
    old_settings=settings()
    old_override=run("launchctl","getenv","CODEX_CLI_PATH",check=False).stdout.strip()
    old_executor_override=run("launchctl","getenv",EXECUTOR_OVERRIDE,check=False).stdout.strip()
    if old_override and old_override!=str(Path.home()/".local/bin/codex-agy"):
        raise RuntimeError("An unmanaged desktop override is active; it was not changed")
    if old_executor_override and old_executor_override!=old_settings["stockCli"]:
        raise RuntimeError("An unmanaged Local Work executor override is active; it was not changed")
    if old_plist:
        old=plistlib.loads(old_plist)
        if old.get("Label")!=LABEL or str(INSTALL_ROOT) not in str(old):
            raise RuntimeError("An unmanaged launch agent was not changed")
    try:_activate(args)
    except BaseException:
        run("launchctl","bootout",f"gui/{os.getuid()}",str(PLIST),check=False)
        if old_plist:
            PLIST.write_bytes(old_plist)
            run("launchctl","bootstrap",f"gui/{os.getuid()}",str(PLIST),check=False)
        else:PLIST.unlink(missing_ok=True)
        if old_override:run("launchctl","setenv","CODEX_CLI_PATH",old_override,check=False)
        else:run("launchctl","unsetenv","CODEX_CLI_PATH",check=False)
        if old_executor_override:run("launchctl","setenv",EXECUTOR_OVERRIDE,old_executor_override,check=False)
        else:run("launchctl","unsetenv",EXECUTOR_OVERRIDE,check=False)
        write_json(INSTALL_ROOT/"installation.json",old_settings)
        raise

@contextlib.contextmanager
def maintenance():
    INSTALL_ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (INSTALL_ROOT/"deployment.lock").open("a+") as lock:
        os.fchmod(lock.fileno(),0o600)
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError("Another deployment is already in progress") from None
        if (INSTALL_ROOT/"state/bridge.sock").exists():
            with contextlib.suppress(ConnectionRefusedError,FileNotFoundError):rpc("maintenance.enter")
        try:
            ensure_idle()
            yield
        finally:
            if (INSTALL_ROOT/"state/bridge.sock").exists():
                with contextlib.suppress(OSError,ValueError,RuntimeError):rpc("maintenance.exit")

def rollback(args):
    ensure_idle();config=settings()
    managed=str(Path.home()/".local/bin/codex-agy")
    current=run("launchctl","getenv","CODEX_CLI_PATH",check=False).stdout.strip()
    if current==managed:
        if config.get("previousDesktopOverride"):run("launchctl","setenv","CODEX_CLI_PATH",config["previousDesktopOverride"])
        else:run("launchctl","unsetenv","CODEX_CLI_PATH")
    executor=run("launchctl","getenv",EXECUTOR_OVERRIDE,check=False).stdout.strip()
    if config.get("managedExecutorCli") and executor==config["managedExecutorCli"]:
        if config.get("previousExecutorOverride"):run("launchctl","setenv",EXECUTOR_OVERRIDE,config["previousExecutorOverride"])
        else:run("launchctl","unsetenv",EXECUTOR_OVERRIDE)
    run("launchctl","bootout",f"gui/{os.getuid()}",str(PLIST),check=False)
    PLIST.unlink(missing_ok=True)
    config["desktopActivated"]=False;write_json(INSTALL_ROOT/"installation.json",config)
    print(json.dumps({"desktopUsesStockOnRestart":True,"historyPreserved":True,"releasePreserved":True}))

def main():
    parser=argparse.ArgumentParser();sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("install");p.add_argument("release",type=Path);p.add_argument("--stock-cli",type=Path,default=Path(DEFAULT_STOCK));p.add_argument("--agy",type=Path,default=Path.home()/".local/bin/agy")
    sub.add_parser("activate");sub.add_parser("rollback");sub.add_parser("status")
    args=parser.parse_args()
    if args.command=="status":
        print(json.dumps({"installation":settings() if (INSTALL_ROOT/"installation.json").exists() else None,
            "desktopOverride":run("launchctl","getenv","CODEX_CLI_PATH",check=False).stdout.strip(),
            "localWorkExecutorOverride":run("launchctl","getenv",EXECUTOR_OVERRIDE,check=False).stdout.strip()},indent=2))
    else:
        with maintenance():globals()[args.command](args)

if __name__=="__main__":main()
