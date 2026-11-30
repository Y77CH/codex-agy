"""Durable bridge state; Codex's database and credentials are never edited."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
import re

from .errors import BridgeError

TERMINAL = {"completed", "failed", "interrupted"}
ACTIVE = {"prepared", "dispatched", "running", "waitingOnApproval", "cancelling"}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def sync_directory(path):
    descriptor=os.open(path,os.O_RDONLY)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)


class Store:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.stat().st_uid != os.getuid():
            raise BridgeError("unsafe_state", "Bridge state is owned by a different user")
        self.directory.chmod(0o700)
        self.db = sqlite3.connect(self.directory / "bridge.sqlite", isolation_level=None)
        (self.directory / "bridge.sqlite").chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise BridgeError("state_version", "A newer bridge owns this database; do not downgrade it")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
          id TEXT PRIMARY KEY, cwd TEXT NOT NULL, native_id TEXT,
          parent_id TEXT, side_chat INTEGER NOT NULL DEFAULT 0,
          delivered_seq INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
          updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS turns (
          id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
          request_hash TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL,
          model TEXT NOT NULL, effort TEXT, error TEXT, created REAL NOT NULL, updated REAL NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_turn ON turns(chat_id)
          WHERE status NOT IN ('completed','failed','interrupted');
        CREATE TABLE IF NOT EXISTS events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL REFERENCES chats(id),
          turn_id TEXT, event_key TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
          created REAL NOT NULL, UNIQUE(chat_id,event_key)
        );
        CREATE INDEX IF NOT EXISTS events_by_turn ON events(turn_id,seq);
        CREATE TABLE IF NOT EXISTS approvals (
          id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id),
          backend_request TEXT NOT NULL, options TEXT NOT NULL, status TEXT NOT NULL,
          choice TEXT, created REAL NOT NULL, resolved REAL
        );
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        PRAGMA user_version=1;
        """)

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def close(self):
        self.db.close()

    def metadata(self, key, value=None):
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, canonical(value)))
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def chat(self, chat_id):
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if not row:
            raise BridgeError("chat_missing", "The referenced chat has not been registered")
        return dict(row)

    def register(self, chat_id, cwd, parent_id=None, side_chat=False, *, placeholder=False, workspace_update=False):
        if not isinstance(chat_id,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}",chat_id):
            raise BridgeError("chat_id", "Invalid chat identifier")
        path = Path(cwd).resolve(strict=True)
        if not path.is_dir():
            raise BridgeError("workspace", "The workspace is not a directory")
        old = self.db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if old and self.metadata("placeholder:"+chat_id) and not placeholder:
            if old["native_id"] or self.db.execute("SELECT 1 FROM turns WHERE chat_id=?",(chat_id,)).fetchone():
                raise BridgeError("placeholder_state", "An execution session cannot be reclassified")
            self.db.execute("UPDATE chats SET cwd=?,parent_id=?,side_chat=? WHERE id=?",(str(path),parent_id,int(side_chat),chat_id))
            self.metadata("placeholder:"+chat_id,False)
            old=self.db.execute("SELECT * FROM chats WHERE id=?",(chat_id,)).fetchone()
        if old and (old["parent_id"] != parent_id or bool(old["side_chat"]) != bool(side_chat)):
            raise BridgeError("lineage_changed", "Chat lineage is immutable")
        if parent_id:
            self.chat(parent_id)
        if old and old["cwd"] != str(path):
            if not workspace_update:
                raise BridgeError("workspace_changed", "An existing engine session cannot silently move workspaces")
            # Only the native host's current workspace may move an execution
            # session. History lookups and placeholder registration cannot do so.
            with self.transaction():
                active=self.db.execute("SELECT id FROM turns WHERE chat_id=? AND status NOT IN ('completed','failed','interrupted')",(chat_id,)).fetchone()
                if active:
                    raise BridgeError("turn_unsettled", "The current AGY turn must settle before changing its workspace")
                if old["native_id"] and not self.metadata("native-workspace:"+chat_id):
                    self.metadata("native-workspace:"+chat_id,old["cwd"])
                self.db.execute("UPDATE chats SET cwd=?,updated=? WHERE id=?",(str(path),time.time(),chat_id))
                self.event(chat_id,None,"workspace:"+secrets.token_hex(16),"workspace.changed",
                           {"from":old["cwd"],"to":str(path),"nativeSessionId":old["native_id"]})
        self.db.execute("INSERT OR IGNORE INTO chats(id,cwd,parent_id,side_chat,updated) VALUES (?,?,?,?,?)",
                        (chat_id, str(path), parent_id, int(side_chat), time.time()))
        if placeholder and not old:self.metadata("placeholder:"+chat_id,True)
        return self.chat(chat_id)

    def bind_session(self, chat_id, native_id):
        self.db.execute("UPDATE chats SET native_id=?,updated=? WHERE id=?", (native_id,time.time(),chat_id))
        if native_id:self.metadata("native-workspace:"+chat_id,self.chat(chat_id)["cwd"])

    def event(self, chat_id, turn_id, key, kind, payload):
        encoded = canonical(payload)
        old = self.db.execute("SELECT seq,kind,payload FROM events WHERE chat_id=? AND event_key=?", (chat_id,key)).fetchone()
        if old:
            if old["kind"] != kind or old["payload"] != encoded:
                raise BridgeError("event_conflict", "A recorded event ID was reused with different content")
            return old["seq"]
        return self.db.execute("INSERT INTO events(chat_id,turn_id,event_key,kind,payload,created) VALUES (?,?,?,?,?,?)",
                               (chat_id,turn_id,key,kind,encoded,time.time())).lastrowid

    def events(self, chat_id, after=0, through=None, limit=100, kinds=None, turn_id=None):
        self.chat(chat_id)
        if not isinstance(limit,int) or not 1 <= limit <= 200:
            raise BridgeError("page_size", "limit must be between 1 and 200")
        clauses, params = ["chat_id=?", "seq> ?"], [chat_id,after]
        if through is not None:
            clauses.append("seq<= ?");params.append(through)
        if kinds:
            clauses.append("kind IN ("+",".join("?" for _ in kinds)+")");params.extend(kinds)
        if turn_id:
            clauses.append("turn_id=?");params.append(turn_id)
        rows = self.db.execute("SELECT * FROM events WHERE "+" AND ".join(clauses)+" ORDER BY seq LIMIT ?",[*params,limit+1]).fetchall()
        data=[{**dict(r),"payload":json.loads(r["payload"])} for r in rows[:limit]]
        return {"data":data,"nextCursor":data[-1]["seq"] if len(rows)>limit else None}

    def begin(self, request):
        chat_id, turn_id = request["threadId"], request["turnId"]
        with self.transaction():
            existing=self.db.execute("SELECT * FROM turns WHERE id=?",(turn_id,)).fetchone()
            if existing:
                if existing["request_hash"] != fingerprint(request):
                    raise BridgeError("turn_conflict", "A turn ID cannot be reused for another request")
                return dict(existing), False
            self.chat(chat_id)
            active=self.db.execute("SELECT id,status FROM turns WHERE chat_id=? AND status NOT IN ('completed','failed','interrupted')",(chat_id,)).fetchone()
            if active:
                raise BridgeError("turn_unsettled", f"Turn {active['id']} remains {active['status']}; it must be reconciled first")
            now=time.time()
            # Written before dispatch can be scheduled. A stale guard is conservative:
            # it blocks switching engines until the owning service reconciles it.
            guards=self.directory/"route-guards";guards.mkdir(mode=0o700,exist_ok=True)
            guard=guards/chat_id
            with guard.open("w") as stream:
                os.fchmod(stream.fileno(),0o600)
                stream.write(turn_id);stream.flush();os.fsync(stream.fileno())
            sync_directory(guards)
            sync_directory(self.directory)
            self.db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",(turn_id,chat_id,fingerprint(request),canonical(request),"prepared",request["model"],request.get("effort"),None,now,now))
        return self.turn(turn_id), True

    def turn(self, turn_id):
        r=self.db.execute("SELECT * FROM turns WHERE id=?",(turn_id,)).fetchone()
        if not r:raise BridgeError("turn_missing", "Unknown turn")
        return dict(r)

    def transition(self, turn_id, status, error=None):
        if status not in ACTIVE | TERMINAL | {"uncertain"}:raise BridgeError("bad_status", "Unknown turn status")
        old=self.turn(turn_id)
        if old["status"] in TERMINAL:
            if old["status"] != status:raise BridgeError("terminal_turn", "A settled turn cannot change its outcome")
            return
        self.db.execute("UPDATE turns SET status=?,error=?,updated=? WHERE id=?",(status,error,time.time(),turn_id))

    def finish(self, turn_id, status, payload):
        if status not in TERMINAL | {"uncertain"}:
            raise BridgeError("bad_status", "Invalid final status")
        with self.transaction():
            turn=self.turn(turn_id)
            self.transition(turn_id,status,payload.get("error"))
            self.event(turn["chat_id"],turn_id,"finish:"+turn_id,"turn.finished",{"status":status,**payload})
            self.db.execute("UPDATE approvals SET status='expired',resolved=? WHERE turn_id=? AND status='pending'",(time.time(),turn_id))
        if status in TERMINAL:self.clear_guard(turn["chat_id"])

    def clear_guard(self, chat_id):
        path=self.directory/"route-guards"/chat_id
        path.unlink(missing_ok=True)
        if path.parent.exists():sync_directory(path.parent)

    def recover(self):
        # A previous service may have dispatched a mutating action before dying.
        # Reconnecting must never replay those prompts automatically.
        rows=self.db.execute("SELECT id,status FROM turns WHERE status NOT IN ('completed','failed','interrupted','uncertain')").fetchall()
        for r in rows:
            if r["status"]=="prepared":self.finish(r["id"],"failed",{"error":"Service restarted before this request was dispatched"})
            else:self.finish(r["id"],"uncertain",{"error":"Service restarted before the backend outcome was confirmed"})
        return len(rows)

    def approval(self, turn_id, request):
        turn=self.turn(turn_id)
        if turn["status"] not in {"dispatched","running","waitingOnApproval"}:
            raise BridgeError("turn_unsettled", "This turn cannot request an approval")
        approval_id=secrets.token_hex(16)
        options=request.get("options",[])
        if not options or len({o["optionId"] for o in options})!=len(options):
            raise BridgeError("bad_approval", "AGY provided invalid permission choices")
        with self.transaction():
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?)",(approval_id,turn_id,canonical(request),canonical(options),"pending",None,time.time(),None))
            self.transition(turn_id,"waitingOnApproval")
            self.event(turn["chat_id"],turn_id,"approval:"+approval_id,"approval.requested",{"approvalId":approval_id,"request":request})
        return approval_id

    def decide(self, approval_id, choice):
        with self.transaction():
            row=self.db.execute("SELECT * FROM approvals WHERE id=?",(approval_id,)).fetchone()
            if not row:raise BridgeError("approval_missing", "Unknown approval")
            if row["status"] == "resolved" and row["choice"] == choice:return dict(row),False
            if row["status"] != "pending":raise BridgeError("approval_stale", "This approval is no longer pending")
            if self.turn(row["turn_id"])["status"] not in {"running","waitingOnApproval","dispatched"}:
                raise BridgeError("approval_stale", "The requesting turn has stopped")
            valid={o["optionId"] for o in json.loads(row["options"])} | {"__cancel__"}
            if choice not in valid:raise BridgeError("approval_choice", "The selected choice was not offered by AGY")
            self.db.execute("UPDATE approvals SET status='resolved',choice=?,resolved=? WHERE id=?",(choice,time.time(),approval_id))
            pending=self.db.execute("SELECT 1 FROM approvals WHERE turn_id=? AND status='pending'",(row["turn_id"],)).fetchone()
            if not pending:self.transition(row["turn_id"],"running")
        return dict(row),True
