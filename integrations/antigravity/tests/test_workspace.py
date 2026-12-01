"""Native-format migration tests use private disposable databases only."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from codex_agy.errors import BridgeError
from codex_agy.workspace import field, fields, migrate_workspace, replace_workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(prefix="cagy-workspace-",dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve()
        self.old=self.root/"old";self.old.mkdir()
        self.new=self.root/"new & destination";self.new.mkdir()
        self.sid=str(uuid.uuid4());self.path=self.root/(self.sid+".db")
        self.backups=self.root/"backups"
        old=self.old.as_uri().encode()
        self.unknown=field(10,b"opaque transcript metadata\x00\xff")+bytes([0xc8,1,1])
        self.legacy_unknown=field(8,b"keep exactly")
        self.metadata=field(1,field(1,old)+field(2,b"old git root")+field(3,b"old repo")+field(4,b"old branch")+self.legacy_unknown)+field(7,old)+field(7,b"file:///extra-root")+self.unknown
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE trajectory_metadata_blob(id TEXT PRIMARY KEY,data BLOB)")
            db.execute("INSERT INTO trajectory_metadata_blob VALUES('main',?)",(self.metadata,))
            for table in ["steps","gen_metadata","executor_metadata","parent_references","battle_mode_infos","trajectory_meta"]:
                db.execute(f"CREATE TABLE {table}(idx INTEGER PRIMARY KEY,data BLOB)")
                db.execute(f"INSERT INTO {table} VALUES(1,?)",(b"native history\x00\xff"+table.encode(),))
        self.before=self.snapshot(self.path)

    def snapshot(self,path):
        with sqlite3.connect(path) as db:
            return {name:db.execute(f'SELECT * FROM "{name}"').fetchall() for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def migrate(self,**kwargs):
        return migrate_workspace(self.sid,str(self.old),str(self.new),self.backups,kwargs.pop("version","1.5.20"),conversations=self.root,**kwargs)

    def test_only_workspace_metadata_changes_and_backup_retains_all_history(self):
        result=self.migrate()
        after=self.snapshot(self.path)
        blob=after.pop("trajectory_metadata_blob")[0][1]
        expected=dict(self.before);expected.pop("trajectory_metadata_blob")
        self.assertEqual(after,expected)
        self.assertEqual(self.snapshot(result["backup"]),self.before)
        self.assertEqual(Path(result["backup"]).stat().st_mode&0o777,0o600)
        entries=list(fields(blob))
        self.assertEqual([v for n,w,v,r in entries if n==7],[self.new.as_uri().encode(),b"file:///extra-root"])
        self.assertTrue(blob.endswith(self.unknown))
        legacy=next(v for n,w,v,r in entries if n==1)
        self.assertEqual(legacy,field(1,self.new.as_uri().encode())+self.legacy_unknown)
        self.assertEqual(result["nativeSessionId"],self.sid)

    def test_crash_after_native_commit_can_retry_without_duplicate_migration(self):
        first=self.migrate();saved=self.snapshot(self.path)
        retry=self.migrate()
        self.assertTrue(retry["alreadyApplied"])
        self.assertEqual(self.snapshot(self.path),saved)
        self.assertEqual(list(self.backups.iterdir()),[Path(first["backup"])])
        migrate_workspace(self.sid,str(self.new),str(self.old),self.backups,"1.5.20",conversations=self.root)
        blob=self.snapshot(self.path)["trajectory_metadata_blob"][0][1]
        self.assertEqual([v for n,w,v,r in fields(blob) if n==7][0],self.old.as_uri().encode())

    def test_agy_1_5_21_migrates_the_same_native_format(self):
        result=self.migrate(version="1.5.21")
        self.assertEqual(self.snapshot(result["backup"]),self.before)
        self.assertEqual(result["nativeSessionId"],self.sid)

    def test_unknown_engine_version_fails_before_native_mutation(self):
        with self.assertRaises(BridgeError) as error:self.migrate(version="1.5.22")
        self.assertEqual(error.exception.code,"workspace_version")
        self.assertEqual(self.snapshot(self.path),self.before)
        self.assertFalse(self.backups.exists())

    def test_native_workspace_conflict_fails_without_mutation(self):
        with self.assertRaises(BridgeError) as error:
            migrate_workspace(self.sid,"/unrelated",str(self.new),self.backups,"1.5.20",conversations=self.root)
        self.assertEqual(error.exception.code,"workspace_conflict")
        self.assertEqual(self.snapshot(self.path),self.before)
        self.assertEqual(list(self.backups.iterdir()),[])

    def test_schema_version_and_malformed_metadata_are_rejected(self):
        with sqlite3.connect(self.path) as db:db.execute("PRAGMA user_version=2")
        with self.assertRaises(BridgeError):self.migrate()
        self.assertEqual(self.snapshot(self.path),self.before)
        for blob in [b"",b"\x3a\x7fshort",b"\x00",b"\x0b",field(7,b"file:///different")]:
            with self.subTest(blob=blob),self.assertRaises(BridgeError):
                replace_workspace(blob,self.old.as_uri().encode(),self.new.as_uri().encode())

    def test_backup_failure_rolls_back_and_releases_native_lock(self):
        with patch("codex_agy.workspace.sync_directory",side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):self.migrate()
        self.assertEqual(self.snapshot(self.path),self.before)
        self.migrate()

    def test_symlink_and_invalid_session_ids_are_rejected(self):
        other=self.root/"target.db";self.path.rename(other);self.path.symlink_to(other)
        with self.assertRaises(BridgeError):self.migrate()
        with self.assertRaises(BridgeError):
            migrate_workspace("../"+self.sid,str(self.old),str(self.new),self.backups,"1.5.20",conversations=self.root)
        self.assertEqual(self.snapshot(other),self.before)
