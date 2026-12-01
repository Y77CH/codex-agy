"""Guarded, offline workspace migration for AGY 1.5.20/1.5.21's saved session format.

ACP load/resume does not change the saved command directory. Only workspace
metadata is rewritten; every transcript table and unknown protobuf field stays
untouched. The caller must close its ACP worker and reject unsettled turns first.
"""
import hashlib
import os
from pathlib import Path
import sqlite3
import uuid

from .errors import BridgeError
from .store import sync_directory

SUPPORTED_VERSIONS = {"1.5.20", "1.5.21"}


def varint(value):
    data=bytearray()
    while value>127:
        data.append((value&127)|128);value>>=7
    data.append(value)
    return bytes(data)


def field(number, value):
    return varint((number<<3)|2)+varint(len(value))+value


def fields(data):
    def integer(offset):
        value=shift=0
        while offset<len(data) and shift<70:
            byte=data[offset];offset+=1;value|=(byte&127)<<shift
            if byte<128:return value,offset
            shift+=7
        raise BridgeError("workspace_format", "Invalid saved workspace metadata")
    offset=0
    while offset<len(data):
        start=offset;tag,offset=integer(offset);number,wire=tag>>3,tag&7
        if number==0:raise BridgeError("workspace_format", "Invalid saved workspace field")
        value=None
        if wire==0:_,offset=integer(offset)
        elif wire==2:
            size,offset=integer(offset);value=data[offset:offset+size];offset+=size
        elif wire in (1,5):offset+=8 if wire==1 else 4
        else:raise BridgeError("workspace_format", "Unsupported saved workspace field")
        if offset>len(data):raise BridgeError("workspace_format", "Truncated saved workspace metadata")
        yield number,wire,value,data[start:offset]


def replace_workspace(data, old_uri, new_uri):
    entries=list(fields(data))
    roots=[value for number,wire,value,_ in entries if number==7 and wire==2]
    if not roots or roots[0] not in (old_uri,new_uri):
        raise BridgeError("workspace_conflict", "AGY's saved workspace differs from the bridge; no native state was changed")
    if roots[0]==new_uri:return data
    if roots.count(old_uri)!=1 or new_uri in roots:
        raise BridgeError("workspace_conflict", "Ambiguous AGY workspace roots; no native state was changed")
    output=[]
    for number,wire,value,raw in entries:
        if number==7:
            if wire!=2:raise BridgeError("workspace_format", "Invalid AGY workspace root")
            output.append(field(7,new_uri) if value==old_uri else raw)
        elif number==1:
            if wire!=2:raise BridgeError("workspace_format", "Invalid legacy AGY workspace metadata")
            legacy=list(fields(value))
            paths=[v for n,w,v,_ in legacy if n==1 and w==2]
            if paths==[old_uri]:
                # Git root/repository/branch describe the old workspace, not the
                # conversation history. Drop those stale derived fields only.
                output.append(field(1,b''.join(field(1,new_uri) if n==1 else r for n,w,v,r in legacy if n not in (2,3,4))))
            else:output.append(raw)
        else:output.append(raw)
    return b''.join(output)


def migrate_workspace(native_id, old_cwd, new_cwd, backup_root, version, *, conversations=None):
    if version not in SUPPORTED_VERSIONS:
        raise BridgeError("workspace_version", f"Workspace migration requires verified AGY {', '.join(sorted(SUPPORTED_VERSIONS))}; installed version is {version!r}")
    try:
        if str(uuid.UUID(native_id))!=native_id:raise ValueError("Noncanonical UUID")
    except (ValueError,TypeError,AttributeError) as error:
        raise BridgeError("workspace_session", "Invalid native AGY session identifier") from error
    directory=Path(conversations) if conversations else Path.home()/".gemini/antigravity-cli/conversations"
    path=directory/(native_id+".db")
    if path.is_symlink() or not path.is_file() or path.stat().st_uid!=os.getuid():
        raise BridgeError("workspace_session", "The native AGY session database is missing or has unexpected ownership")
    old_uri=Path(old_cwd).as_uri().encode();new_uri=Path(new_cwd).resolve(strict=True).as_uri().encode()
    backup_root=Path(backup_root);backup_root.mkdir(parents=True,mode=0o700,exist_ok=True);backup_root.chmod(0o700)
    connection=sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=2,isolation_level=None)
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0]!=1:
            raise BridgeError("workspace_format", "Unsupported native AGY database version")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        rows=connection.execute("SELECT id,data FROM trajectory_metadata_blob").fetchall()
        if len(rows)!=1 or rows[0][0]!="main":
            raise BridgeError("workspace_format", "Unexpected native AGY workspace metadata layout")
        before=rows[0][1];after=replace_workspace(before,old_uri,new_uri)
        if after==before:
            connection.execute("ROLLBACK")
            return {"nativeSessionId":native_id,"alreadyApplied":True}
        backup=backup_root/(native_id+"-"+uuid.uuid4().hex+".sqlite")
        fd=os.open(backup,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
        source=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)
        target=sqlite3.connect(backup)
        try:source.backup(target)
        finally:target.close();source.close()
        with backup.open("rb") as stream:os.fsync(stream.fileno())
        sync_directory(backup_root)
        connection.execute("UPDATE trajectory_metadata_blob SET data=? WHERE id='main' AND data=?",(after,before))
        if connection.execute("SELECT changes()").fetchone()[0]!=1:
            raise BridgeError("workspace_conflict", "Native workspace metadata changed during migration")
        if connection.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise BridgeError("workspace_integrity", "Native session integrity check failed; migration was rolled back")
        connection.execute("COMMIT")
        return {"nativeSessionId":native_id,"from":old_cwd,"to":new_cwd,"backup":str(backup),
                "beforeSha256":hashlib.sha256(before).hexdigest(),"afterSha256":hashlib.sha256(after).hexdigest()}
    except sqlite3.Error as error:
        raise BridgeError("workspace_storage", "Native AGY workspace migration failed; no prompt was dispatched") from error
    finally:
        if connection.in_transaction:connection.execute("ROLLBACK")
        connection.close()
