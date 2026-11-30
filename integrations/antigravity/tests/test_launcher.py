"""Login restoration must preserve the independent desktop executor route."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("launcher",ROOT/"scripts/launcher.py")
launcher=importlib.util.module_from_spec(spec);spec.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def test_login_restores_only_an_owned_executor_route(self):
        key="CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH"
        for owned,current,expected in [(True,"","/fixture/codex"),(True,"/fixture/codex","/fixture/codex"),(True,"/other/executor",None),(False,"",None)]:
            with self.subTest(owned=owned,current=current),tempfile.TemporaryDirectory() as temporary:
                home=Path(temporary);root=home/".local/share/codex-agy";release=root/"release";release.mkdir(parents=True)
                (root/"current").symlink_to(release)
                settings={"stockCli":"/fixture/codex","agy":"/fixture/agy","desktopActivated":True}
                if owned:settings["managedExecutorCli"]="/fixture/codex"
                (root/"installation.json").write_text(json.dumps(settings))
                (release/"manifest.json").write_text(json.dumps({"upstream":{"tag":"rust-v0.171.0-alpha.13.2"}}))
                calls=[]
                def run(args,**kwargs):
                    calls.append(args);return SimpleNamespace(stdout=current if args[:2]==["launchctl","getenv"] else "",returncode=0)
                with patch.object(Path,"home",return_value=home),patch.object(launcher.sys,"argv",["codex-agy","--serve"]),patch.object(launcher.subprocess,"check_output",return_value="codex-cli 0.171.0-alpha.13.2"),patch.object(launcher.subprocess,"run",side_effect=run),patch("codex_agy.service.serve",new_callable=AsyncMock):
                    launcher.main()
                writes=[c for c in calls if c[:3]==["launchctl","setenv",key]]
                self.assertEqual(writes,[["launchctl","setenv",key,expected]] if expected else [])


if __name__=="__main__":unittest.main()
