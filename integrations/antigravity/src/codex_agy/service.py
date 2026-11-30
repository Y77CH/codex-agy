"""Private local control socket, replayable events, and a single execution owner."""

import asyncio
import contextlib
import fcntl
import json
import os
from pathlib import Path
import signal

from . import PROTOCOL_VERSION
from .acp import MAX_FRAME
from .engine import Engine
from .errors import BridgeError
from .history import import_items, read, scope
from .native import NativeHistory
from .store import Store


class Service:
    def __init__(self, directory, command, native_cli=None):
        self.store=Store(Path(directory))
        self.socket=self.store.directory/"bridge.sock"
        if len(os.fsencode(self.socket))>100:raise BridgeError("socket_path", "Choose a shorter bridge state directory")
        self.engine=Engine(self.store,command,self.socket)
        self.native=NativeHistory(native_cli,self.store)
        self.server=None
        self.lock=None
        self.clients=set()
        self.draining=bool(self.store.metadata("maintenance"))

    async def start(self):
        self.lock=(self.store.directory/"service.lock").open("a+")
        try:fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close();self.lock=None
            raise BridgeError("already_running", "Another bridge process owns this state directory")
        if self.socket.exists():self.socket.unlink()
        self.store.recover()
        self.server=await asyncio.start_unix_server(self.connection,path=self.socket,limit=MAX_FRAME)
        self.socket.chmod(0o600)
        (self.store.directory/"service.json").write_text(json.dumps({"pid":os.getpid(),"protocol":PROTOCOL_VERSION,"socket":str(self.socket)}))
        (self.store.directory/"service.json").chmod(0o600)

    async def dispatch(self, method, params):
        if method=="hello":return {"protocol":PROTOCOL_VERSION,"pid":os.getpid(),"draining":self.draining}
        if method=="maintenance.enter":
            if self.store.db.execute("SELECT 1 FROM turns WHERE status NOT IN ('completed','failed','interrupted')").fetchone():
                raise BridgeError("active_work", "AGY work must settle before maintenance")
            self.draining=True
            self.store.metadata("maintenance",True)
            return {"draining":True}
        if method=="maintenance.exit":
            self.draining=False
            self.store.metadata("maintenance",False)
            return {"draining":False}
        if method=="catalog":return await self.engine.catalog(params.get("cwd"),params.get("refresh",False))
        if method=="history.import":
            if parent:=params.get("parentId"):
                if not self.store.db.execute("SELECT 1 FROM chats WHERE id=?",(parent,)).fetchone():
                    self.store.register(parent,params["cwd"],placeholder=True)
            self.store.register(params["threadId"],params["cwd"],params.get("parentId"),params.get("sideChat",False),workspace_update=True)
            import_items(self.store,params["threadId"],params.get("items",[]))
            return {"accepted":True}
        if method=="history.read":
            target,_=scope(self.store,params["owner"],params)
            if target!=params["owner"]:await self.native.refresh(target,params["owner"])
            return read(self.store,params["owner"],params)
        if method=="turn.start":
            if self.draining:raise BridgeError("maintenance", "AGY is being updated; no request was dispatched")
            return self.engine.start(params)
        if method=="turn.status":
            turn=self.store.turn(params["turnId"])
            return {k:turn[k] for k in ["id","chat_id","status","model","effort","error"]}
        if method=="turn.lookupNative":
            row=self.store.db.execute("SELECT id,status FROM turns WHERE chat_id=? AND json_extract(request,'$.nativeTurnId')=? ORDER BY created DESC LIMIT 1",(params["threadId"],params["nativeTurnId"])).fetchone()
            return {"turnId":row["id"],"status":row["status"]} if row else {"turnId":None}
        if method=="turn.cancel":return await self.engine.cancel(params["turnId"])
        if method in {"chat.status","chat.cancel"}:
            if method=="chat.cancel":
                self.store.metadata("cancel-native:"+params["threadId"]+":"+params["nativeTurnId"],True)
            row=self.store.db.execute("SELECT * FROM turns WHERE chat_id=? ORDER BY created DESC LIMIT 1",(params["threadId"],)).fetchone()
            if not row:return {"status":"idle"}
            if method=="chat.cancel":
                original=json.loads(row["request"])
                if original.get("nativeTurnId",row["id"])!=params["nativeTurnId"]:
                    return {"status":"interrupted","turnId":None,"cancelledBeforeDispatch":True}
                await self.engine.cancel(row["id"])
            turn=self.store.turn(row["id"])
            return {"status":turn["status"],"turnId":turn["id"],"error":turn["error"]}
        if method=="approval.respond":return self.engine.approve(params["approvalId"],params["choice"])
        if method=="approval.status":
            row=self.store.db.execute("SELECT status,choice FROM approvals WHERE id=?",(params["approvalId"],)).fetchone()
            if not row:raise BridgeError("approval_missing", "Unknown approval")
            return dict(row)
        if method=="events":
            turn=self.store.turn(params["turnId"])
            after=int(params.get("after",0))
            def page():return self.store.events(turn["chat_id"],after=after,turn_id=turn["id"],limit=100)
            result=page()
            if not result["data"] and params.get("waitMs",0):
                self.engine.changed.clear()
                result=page()
                if not result["data"]:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.engine.changed.wait(),min(25000,max(0,int(params["waitMs"]))) / 1000)
                    result=page()
            result["status"]=self.store.turn(turn["id"])["status"]
            return result
        if method=="turn.resolveUncertain":
            turn=self.store.turn(params["turnId"])
            if turn["status"]!="uncertain":raise BridgeError("turn_state", "Only an uncertain turn can be acknowledged")
            if params.get("acknowledgeNoReplay") is not True:raise BridgeError("acknowledgement", "Explicit acknowledgement is required")
            self.store.transition(turn["id"],"interrupted","User acknowledged unknown backend outcome; work was not replayed")
            self.store.clear_guard(turn["chat_id"])
            await self.engine.emit(turn["chat_id"],turn["id"],"turn.reconciled",{"status":"interrupted","replayed":False})
            return {"status":"interrupted"}
        if method=="chat.archive":
            chat_id=params["threadId"]
            active=self.store.db.execute("SELECT 1 FROM turns WHERE chat_id=? AND status NOT IN ('completed','failed','interrupted')",(chat_id,)).fetchone()
            if active:raise BridgeError("active_chat", "Resolve or cancel active work before archiving")
            self.store.db.execute("UPDATE chats SET archived=1 WHERE id=?",(chat_id,))
            return {"archived":True,"nativeArchiveSupported":False}
        raise BridgeError("method", "Unknown bridge operation")

    async def connection(self, reader, writer):
        self.clients.add(writer)
        try:
            while line:=await asyncio.wait_for(reader.readline(),120):
                request_id=None
                try:
                    message=json.loads(line)
                    request_id=message.get("id")
                    if message.get("protocol")!=PROTOCOL_VERSION:raise BridgeError("protocol", "Bridge protocol version mismatch")
                    result=await self.dispatch(message["method"],message.get("params",{}))
                    response={"id":request_id,"result":result}
                except BridgeError as error:response={"id":request_id,"error":error.wire()}
                except (KeyError,TypeError,ValueError):response={"id":request_id,"error":{"code":"invalid_request","message":"Invalid request parameters"}}
                except Exception:response={"id":request_id,"error":{"code":"internal","message":"Bridge operation failed; no automatic replay was attempted"}}
                writer.write((json.dumps(response,ensure_ascii=False)+"\n").encode());await writer.drain()
        except (ConnectionError,TimeoutError,ValueError):pass
        finally:
            self.clients.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError):await writer.wait_closed()

    async def close(self):
        if self.server:self.server.close();await self.server.wait_closed()
        await self.engine.close()
        for writer in list(self.clients):writer.close()
        if self.lock:
            self.socket.unlink(missing_ok=True)
            (self.store.directory/"service.json").unlink(missing_ok=True)
            self.lock.close()
        self.store.close()


async def serve(directory, command, native_cli=None):
    service=Service(directory,command,native_cli)
    await service.start()
    stop=asyncio.Event()
    loop=asyncio.get_running_loop()
    for sig in [signal.SIGINT,signal.SIGTERM]:loop.add_signal_handler(sig,stop.set)
    async def maintenance():
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):await asyncio.wait_for(stop.wait(),60)
            if not stop.is_set():await service.engine.maintain()
    background=asyncio.create_task(maintenance())
    try:await stop.wait()
    finally:
        background.cancel()
        with contextlib.suppress(asyncio.CancelledError):await background
        await service.close()


async def request(socket, method, params=None, timeout=40):
    reader,writer=await asyncio.open_unix_connection(socket,limit=MAX_FRAME)
    try:
        writer.write((json.dumps({"protocol":PROTOCOL_VERSION,"id":1,"method":method,"params":params or {}})+"\n").encode())
        await writer.drain()
        reply=json.loads(await asyncio.wait_for(reader.readline(),timeout))
        if "error" in reply:raise BridgeError(reply["error"]["code"],reply["error"]["message"])
        return reply["result"]
    finally:
        writer.close()
        await writer.wait_closed()
