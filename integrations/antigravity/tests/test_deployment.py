"""Deployment failures must preserve the user's existing host and configuration."""
import hashlib
import importlib.util
import json
from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("manage",ROOT/"scripts/manage.py")
manage=importlib.util.module_from_spec(spec);spec.loader.exec_module(manage)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.home=Path(self.temporary.name)
        self.root=self.home/"installation";self.root.mkdir()
        self.plist=self.home/"agents/bridge.plist";self.plist.parent.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(manage,"INSTALL_ROOT",self.root).start()
        patch.object(manage,"PLIST",self.plist).start()
        patch.object(Path,"home",return_value=self.home).start()
        self.calls=[];self.overrides={}
        def run(*args,**kwargs):
            self.calls.append(args)
            if args[:2]==("launchctl","getenv"):return SimpleNamespace(stdout=self.overrides.get(args[2],""),returncode=0)
            if args[:2]==("launchctl","setenv"):self.overrides[args[2]]=args[3]
            if args[:2]==("launchctl","unsetenv"):self.overrides.pop(args[2],None)
            return SimpleNamespace(stdout="codex-cli 0.171.0-alpha.13.2\n",returncode=0)
        patch.object(manage,"run",side_effect=run).start()
        self.release=self.root/"releases/release";self.release.mkdir(parents=True)
        files={}
        for name in ["bin/codex","bin/codex-code-mode-host","launcher.py","lib/codex_agy/service.py","upstream.lock.json"]:
            path=self.release/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text("fixture")
            files[name]=hashlib.sha256(path.read_bytes()).hexdigest()
        (self.release/"manifest.json").write_text(json.dumps({"buildId":"release","upstream":{"tag":"rust-v0.171.0-alpha.13.2"},"files":files}))
        (self.root/"current").symlink_to(self.release)
        self.config={"python":"/fixture/python","stockCli":"/fixture/codex","agy":"/fixture/agy"}
        manage.write_json(self.root/"installation.json",self.config)

    @property
    def override(self):return self.overrides.get("CODEX_CLI_PATH","")

    @override.setter
    def override(self,value):self.overrides["CODEX_CLI_PATH"]=value

    def test_activation_splits_model_host_and_signed_local_executor(self):
        with patch.object(manage,"rpc",return_value={"protocol":1}):
            manage.activate(SimpleNamespace())
        self.assertEqual(self.override,str(self.home/".local/bin/codex-agy"))
        self.assertEqual(self.overrides[manage.EXECUTOR_OVERRIDE],self.config["stockCli"])
        self.assertEqual(manage.settings()["previousExecutorOverride"],"")
        self.assertEqual(manage.settings()["managedExecutorCli"],self.config["stockCli"])

    def test_unmanaged_executor_is_rejected_before_stopping_service(self):
        self.overrides[manage.EXECUTOR_OVERRIDE]="/other/executor"
        with self.assertRaises(RuntimeError):manage.activate(SimpleNamespace())
        self.assertEqual(self.overrides[manage.EXECUTOR_OVERRIDE],"/other/executor")
        self.assertFalse(any(c[:2]==("launchctl","bootout") for c in self.calls))
        self.assertEqual(manage.settings(),self.config)

    def test_partial_environment_activation_restores_both_routes(self):
        original_run=manage.run
        def run(*args,**kwargs):
            if args[:3]==("launchctl","setenv","CODEX_CLI_PATH") and kwargs.get("check",True):
                raise RuntimeError("fixture launchctl failed")
            return original_run(*args,**kwargs)
        with patch.object(manage,"rpc",return_value={"protocol":1}),patch.object(manage,"run",side_effect=run):
            with self.assertRaises(RuntimeError):manage.activate(SimpleNamespace())
        self.assertEqual(self.overrides,{})
        self.assertEqual(manage.settings(),self.config)

    def test_rollback_restores_executor_baseline_without_overwriting_later_edits(self):
        for current,previous,expected in [("/fixture/codex","",""),("/fixture/codex","/fixture/codex","/fixture/codex"),("/other/executor","","/other/executor")]:
            with self.subTest(current=current,previous=previous):
                manage.write_json(self.root/"installation.json",{**self.config,"managedExecutorCli":"/fixture/codex","previousExecutorOverride":previous})
                self.overrides[manage.EXECUTOR_OVERRIDE]=current
                manage.rollback(SimpleNamespace())
                self.assertEqual(self.overrides.get(manage.EXECUTOR_OVERRIDE,""),expected)

    def test_failed_service_catalog_restores_previous_activation(self):
        old=plistlib.dumps({"Label":manage.LABEL,"ProgramArguments":[str(self.root/"old-launcher")]})
        self.plist.write_bytes(old)
        def rpc(method,*args,**kwargs):
            if method=="catalog":raise RuntimeError("fixture catalog unavailable")
            return {"protocol":1}
        with patch.object(manage,"rpc",side_effect=rpc):
            with self.assertRaises(RuntimeError):manage.activate(SimpleNamespace())
        self.assertEqual(self.plist.read_bytes(),old)
        self.assertEqual(manage.settings(),self.config)
        self.assertEqual(self.override,"")

    def test_unmanaged_launch_agent_is_not_stopped_or_changed(self):
        old=plistlib.dumps({"Label":"another.owner","ProgramArguments":["unrelated"]})
        self.plist.write_bytes(old)
        with self.assertRaises(RuntimeError):manage.activate(SimpleNamespace())
        self.assertEqual(self.plist.read_bytes(),old)
        self.assertFalse(any(c[:2]==("launchctl","bootout") for c in self.calls))

    def test_unmanaged_desktop_override_is_not_changed(self):
        self.override="/other/host"
        with self.assertRaises(RuntimeError):manage.activate(SimpleNamespace())
        self.assertEqual(self.override,"/other/host")
        self.assertFalse(self.plist.exists())

    def test_release_tampering_fails_before_activation(self):
        (self.release/"bin/codex").write_text("changed")
        with self.assertRaises(RuntimeError):manage.validate_release(self.release)
        self.assertEqual(self.calls,[])

    def test_rollback_retains_state_and_release(self):
        self.override=str(self.home/".local/bin/codex-agy")
        self.plist.write_bytes(plistlib.dumps({"Label":manage.LABEL}))
        manage.rollback(SimpleNamespace())
        self.assertEqual(self.override,"")
        self.assertTrue(self.release.exists())
        self.assertFalse(manage.settings()["desktopActivated"])

    def test_deployments_are_exclusive(self):
        with manage.maintenance():
            with self.assertRaises(RuntimeError):
                with manage.maintenance():pass


if __name__=="__main__":unittest.main()
