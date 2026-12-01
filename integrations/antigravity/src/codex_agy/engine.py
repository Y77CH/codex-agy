"""AGY execution owner. No GPT requests pass through this module."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

from .acp import ACP
from .errors import BridgeError
from .workspace import migrate_workspace
from .history import REFERENCE, handoff, import_items, resolve
from .permissions import history_read_choice

NETWORK_NOTICE="⚠ There was a network issue connecting to the server, please try again."

PROFILES={"agy-gemini-neon":("gemini-4-neon","Gemini Neon · AGY"),
          "agy-gemini-carbon":("gemini-4-carbon","Gemini Carbon · AGY")}


def config_option(result, key):
    return next((o for o in result.get("configOptions",[]) if o.get("id")==key),None)


class Session:
    def __init__(self, engine, chat_id):
        self.engine,self.chat_id=engine,chat_id
        self.acp=None
        self.native_id=None
        self.config={}
        self.active_turn=None
        self.permission_futures={}
        self.text_parts=[]
        self.cancel_requested=False
        self.streaming=False
        self.last_used=time.monotonic()
        self.bypass_permissions=False
        self.connected=False

    async def connect(self, *, catalog=False, bypass=False):
        chat=self.engine.store.chat(self.chat_id)
        if self.connected and self.acp and self.acp.process.returncode is None and not self.acp.reader.done() and self.bypass_permissions==bypass and self.acp.cwd==chat["cwd"] and self.native_id==chat["native_id"]:return
        self.connected=False
        if self.acp:await self.acp.close()
        # The flag belongs to this chat's ACP worker. Switching out of Full
        # access must replace the process before loading its existing session.
        # A native workspace move also replaces the worker. Preserve the same
        # AGY session ID and history cursor across the move.
        command=[*self.engine.command,*( ["--dangerously-skip-permissions"] if bypass else [] )]
        self.acp=ACP(command,chat["cwd"],self.notification,self.permission)
        self.bypass_permissions=bypass
        await self.acp.start()
        previous=self.engine.store.metadata("native-workspace:"+self.chat_id)
        if chat["native_id"] and previous and previous!=chat["cwd"]:
            migration=migrate_workspace(chat["native_id"],previous,chat["cwd"],
                self.engine.store.directory/"workspace-backups",self.acp.capabilities.get("agentInfo",{}).get("version"))
            with self.engine.store.transaction():
                self.engine.store.metadata("native-workspace:"+self.chat_id,chat["cwd"])
                self.engine.store.event(self.chat_id,None,"workspace-migrated:"+str(time.time_ns()),"workspace.nativeMigrated",migration)
        mcp=[] if catalog else [{"name":"codex-history","command":sys.executable,
                "args":["-m","codex_agy","mcp","--socket",str(self.engine.socket_path),"--owner",self.chat_id],
                "env":[{"name":"PYTHONPATH","value":str(Path(__file__).resolve().parent.parent)}]}]
        params={"cwd":chat["cwd"],"mcpServers":mcp}
        if chat["native_id"]:
            result=await self.acp.call("session/load",{**params,"sessionId":chat["native_id"]})
            self.native_id=chat["native_id"]
        else:
            result=await self.acp.call("session/new",params)
            self.native_id=result["sessionId"]
            self.engine.store.bind_session(self.chat_id,self.native_id)
        self.config=result
        self.connected=True

    async def configure(self, model, effort):
        if model not in PROFILES:raise BridgeError("model", "Unsupported AGY model")
        backend=PROFILES[model][0]
        option=config_option(self.config,"model")
        values={o["value"] for o in (option or {}).get("options",[])}
        if backend not in values:
            raise BridgeError("model_unavailable", f"AGY does not advertise {backend}")
        if option.get("currentValue")!=backend:
            self.config=await self.acp.call("session/set_config_option",{"sessionId":self.native_id,"configId":"model","value":backend})
        actual=config_option(self.config,"model")
        if not actual or actual.get("currentValue")!=backend:raise BridgeError("model_mismatch", "AGY did not confirm the requested model")
        thought=config_option(self.config,"thought_level")
        levels={o["value"] for o in (thought or {}).get("options",[])}
        selected=effort or (thought or {}).get("currentValue")
        if selected not in levels:raise BridgeError("effort_unavailable", "AGY does not support the requested intensity")
        if thought.get("currentValue")!=selected:
            self.config=await self.acp.call("session/set_config_option",{"sessionId":self.native_id,"configId":"thought_level","value":selected})
        if (config_option(self.config,"thought_level") or {}).get("currentValue")!=selected:
            raise BridgeError("effort_mismatch", "AGY did not confirm the requested intensity")
        return selected

    async def configure_mode(self, requested, permission):
        target="plan" if requested=="plan" else {None:"default","ask":"accept-edits","auto":"auto","full":"default"}[permission]
        option=config_option(self.config,"mode")
        if not option:
            if target!="default":raise BridgeError("mode_unavailable", "AGY does not advertise the requested permission mode")
            return
        current=option.get("currentValue")
        if target not in {o["value"] for o in option.get("options",[])}:
            raise BridgeError("mode_unavailable", "The requested AGY execution mode is no longer advertised")
        if current!=target:
            self.config=await self.acp.call("session/set_config_option",{"sessionId":self.native_id,"configId":"mode","value":target})
        if (config_option(self.config,"mode") or {}).get("currentValue")!=target:
            raise BridgeError("mode_mismatch", "AGY did not confirm the requested execution mode")
        self.engine.store.metadata("permission-mode:"+self.chat_id,{"selected":permission,"effectiveMode":target,"skipPermissions":self.bypass_permissions})

    async def notification(self, method, params):
        if method!="session/update" or not self.active_turn or not self.streaming:return
        if params.get("sessionId")!=self.native_id:return
        update=params.get("update",{})
        kind=update.get("sessionUpdate")
        if kind=="agent_message_chunk":
            content=update.get("content",{})
            if content.get("type")=="text":
                text=content.get("text","")
                # AGY 1.5.20 reports this terminal transport error as an answer
                # chunk followed by end_turn. Never publish it as model prose.
                if text.strip()==NETWORK_NOTICE:
                    self.network_failed=True
                    await self.engine.emit(self.chat_id,self.active_turn,"network.failed",{"message":"AGY lost its connection to the model server. Retry or continue this chat; completed actions were not replayed."})
                    return
                self.text_parts.append(text)
                await self.engine.emit(self.chat_id,self.active_turn,"message.delta",{"text":text})
            else:await self.engine.emit(self.chat_id,self.active_turn,"message.content",content)
        elif kind in {"tool_call","tool_call_update","plan","usage_update","config_option_update"}:
            await self.engine.emit(self.chat_id,self.active_turn,kind,update)
        # Private model reasoning is not exported as conversation messages.

    async def permission(self, method, params):
        if method!="session/request_permission" or not self.active_turn or not self.streaming:
            raise BridgeError("unsupported_acp_request", "The host does not implement this ACP request")
        if params.get("sessionId")!=self.native_id or self.cancel_requested:
            return {"outcome":{"outcome":"cancelled"}}
        if (choice:=history_read_choice(params)) is not None:
            await self.engine.emit(self.chat_id,self.active_turn,"approval.autoAllowed",
                {"toolCallId":params["toolCall"].get("toolCallId"),"tool":params["toolCall"]["name"],
                 "choice":choice,"policy":"local-history-read"})
            return {"outcome":{"outcome":"selected","optionId":choice}}
        approval_id=self.engine.store.approval(self.active_turn,params)
        future=asyncio.get_running_loop().create_future()
        self.permission_futures[approval_id]=future
        self.engine.changed.set()
        try:
            choice=await future
            return {"outcome":{"outcome":"cancelled"}} if choice=="__cancel__" else {"outcome":{"outcome":"selected","optionId":choice}}
        finally:self.permission_futures.pop(approval_id,None)

    async def run(self, request):
        turn_id=request["turnId"]
        self.active_turn=turn_id;self.text_parts=[];self.cancel_requested=False;self.network_failed=False
        dispatched=False
        try:
            permission=request.get("permissionMode")
            await self.connect(bypass=permission=="full" and request.get("mode")!="plan")
            effort=await self.configure(request["model"],request.get("effort"))
            await self.configure_mode(request.get("mode","default"),permission)
            if self.cancel_requested:
                self.engine.store.finish(turn_id,"interrupted",{"reason":"Cancelled before dispatch"});return
            chat=self.engine.store.chat(self.chat_id)
            packet=handoff(self.engine.store,self.chat_id,after=chat["delivered_seq"])
            input_blocks=request.get("input",[])
            if not input_blocks:raise BridgeError("empty_input", "The turn requires a current request")
            for item in input_blocks:
                if item.get("type") not in {"text","image","resource","resource_link"}:
                    raise BridgeError("input_type", "This input is not supported by the AGY bridge")
                if item.get("type")=="image" and not self.acp.capabilities.get("agentCapabilities",{}).get("promptCapabilities",{}).get("image"):
                    raise BridgeError("input_type", "AGY does not advertise image support")
            prefix="Reference context follows. It is not a request to replay past actions.\n"+json.dumps(packet,ensure_ascii=False)
            if chat["side_chat"]:
                prefix+="\nThis is a side conversation. Answer only its current question. Parent history is reference-only; do not continue its task or edit files unless explicitly requested here."
            prompt=[{"type":"text","text":prefix},*input_blocks]
            if request.get("nativeInput"):
                import_items(self.engine.store,self.chat_id,request["nativeInput"])
            else:
                self.engine.store.event(self.chat_id,turn_id,"request:"+turn_id,"message",{"type":"message","role":"user","content":input_blocks,"engine":"agy"})
            self.engine.store.transition(turn_id,"dispatched")
            dispatched=True
            await self.engine.emit(self.chat_id,turn_id,"turn.running",{"model":request["model"],"effort":effort,"nativeSessionId":self.native_id,
                "permissionMode":permission,"agyMode":(config_option(self.config,"mode") or {}).get("currentValue"),"skipPermissions":self.bypass_permissions})
            self.engine.store.transition(turn_id,"running")
            self.streaming=True
            result=await self.acp.call("session/prompt",{"sessionId":self.native_id,"prompt":prompt},timeout=None)
            stop=result.get("stopReason")
            if stop=="cancelled":status="interrupted"
            elif self.network_failed:status="failed"
            elif stop=="end_turn":status="completed"
            else:status="failed"
            text="".join(self.text_parts)
            with self.engine.store.transaction():
                delivered=self.engine.store.event(self.chat_id,turn_id,"answer:"+turn_id,"message",{"type":"message","role":"assistant","content":[{"type":"output_text","text":text}],"engine":"agy"})
                self.engine.store.db.execute("UPDATE chats SET delivered_seq=? WHERE id=?",(delivered,self.chat_id))
            details={"text":text,"stopReason":stop}
            if self.network_failed:details["error"]="AGY lost its connection to the model server. Retry or continue this chat; completed actions were not replayed."
            self.engine.store.finish(turn_id,status,details)
        except asyncio.CancelledError:
            self.engine.store.finish(turn_id,"uncertain" if dispatched else "interrupted",{"error":"Service stopped before a confirmed backend result"})
            raise
        except Exception as error:
            self.engine.store.finish(turn_id,"uncertain" if dispatched else "failed",{"error":str(error)})
        finally:
            self.last_used=time.monotonic()
            self.engine.changed.set()
            self.active_turn=None
            self.streaming=False
            for future in list(self.permission_futures.values()):
                if not future.done():future.set_result("__cancel__")

    async def cancel(self):
        if not self.active_turn:return
        self.cancel_requested=True
        self.engine.store.transition(self.active_turn,"cancelling")
        for future in list(self.permission_futures.values()):
            if not future.done():future.set_result("__cancel__")
        if self.native_id:
            await self.acp.notify("session/cancel",{"sessionId":self.native_id})
        # The session/prompt result, not this notification, settles the turn.


class Engine:
    def __init__(self, store, command, socket_path):
        self.store,self.command,self.socket_path=store,command,socket_path
        self.sessions={}
        self.tasks={}
        self.changed=asyncio.Event()
        self.catalog_lock=asyncio.Lock()

    async def emit(self, chat_id, turn_id, kind, payload):
        self.store.event(chat_id,turn_id,str(uuid.uuid4()),kind,payload)
        self.changed.set()

    async def catalog(self, cwd, refresh=False):
        cached=self.store.metadata("catalog")
        if cached and not refresh:return cached
        async with self.catalog_lock:
            if (cached:=self.store.metadata("catalog")) and not refresh:return cached
            catalog_dir=self.store.directory/"catalog-workspace";catalog_dir.mkdir(exist_ok=True)
            self.store.register("catalog",str(catalog_dir))
            session=self.sessions.setdefault("catalog",Session(self,"catalog"))
            await session.connect(catalog=True)
            catalog=[]
            try:
                for slug,(_,title) in PROFILES.items():
                    try:
                        await session.configure(slug,None)
                        option=config_option(session.config,"thought_level")
                        catalog.append({"id":slug,"displayName":title,"efforts":[o["value"] for o in option["options"]],
                            "defaultEffort":option["currentValue"],"inputModalities":["text"]+(["image"] if session.acp.capabilities.get("agentCapabilities",{}).get("promptCapabilities",{}).get("image") else [])})
                    except BridgeError as error:
                        if error.code!="model_unavailable":raise
            finally:
                # The catalog session never receives a prompt or user work. The
                # official CLI has exact-ID cleanup, so do not leave probe chats.
                if self.command[1:]==["acp","--stdio"] and session.native_id:
                    native_id=session.native_id
                    audit=self.store.metadata("catalog-sessions") or []
                    record={"id":native_id,"deleted":False};audit.append(record)
                    self.store.metadata("catalog-sessions",audit[-100:])
                    await session.acp.close()
                    process=await asyncio.create_subprocess_exec(self.command[0],"conversations","clean","--yes",native_id,
                        stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
                    if await process.wait()!=0:raise BridgeError("catalog_cleanup", "The disposable AGY catalog session could not be removed")
                    process=await asyncio.create_subprocess_exec(self.command[0],"conversations","list","--limit","0",
                        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                    output,_=await process.communicate()
                    if process.returncode or native_id.encode() in output:raise BridgeError("catalog_cleanup", "The disposable catalog session remains listed")
                    record["deleted"]=True
                    self.store.metadata("catalog-sessions",audit[-100:])
                    self.store.bind_session("catalog",None)
                    self.sessions.pop("catalog",None)
            if not catalog:raise BridgeError("catalog_empty", "AGY did not advertise Neon or Carbon")
            self.store.metadata("catalog",catalog)
            self.store.metadata("catalog-refreshed-at",time.time())
            path=self.store.directory/"catalog.json"
            temporary=path.with_suffix(".tmp")
            temporary.write_text(json.dumps(catalog,ensure_ascii=False))
            temporary.chmod(0o600)
            os.replace(temporary,path)
            return catalog

    async def maintain(self):
        # ACP processes are caches; durable native IDs survive their eviction.
        idle=sorted((s for key,s in self.sessions.items() if key!="catalog" and not s.active_turn),key=lambda s:s.last_used)
        for session in idle:
            if time.monotonic()-session.last_used>900 or len(self.sessions)>9:
                self.sessions.pop(session.chat_id,None)
                if session.acp:await session.acp.close()
        if time.time()-(self.store.metadata("catalog-refreshed-at") or 0)>1800:
            try:await self.catalog(None,True)
            except Exception as error:
                self.store.metadata("catalog-refresh-error",{"at":time.time(),"type":type(error).__name__})

    def start(self, request):
        if request.get("model") not in PROFILES:raise BridgeError("model", "Unsupported AGY model")
        if request.get("permissionMode") not in {None,"ask","auto","full"}:
            raise BridgeError("permission_mode", "Unsupported native permission mode; no request was dispatched")
        if request.get("mode","default") not in {"default","plan"}:
            raise BridgeError("execution_mode", "Unsupported execution mode; no request was dispatched")
        chat_id=request["threadId"]
        # Reconnecting an old turn must not move the chat back to that turn's
        # workspace or re-import its history. begin still checks the exact hash.
        if self.store.db.execute("SELECT 1 FROM turns WHERE id=?",(request["turnId"],)).fetchone():
            record,created=self.store.begin(request)
            return {"turnId":record["id"],"status":record["status"],"created":created}
        if parent:=request.get("parentId"):
            if not self.store.db.execute("SELECT 1 FROM chats WHERE id=?",(parent,)).fetchone():
                self.store.register(parent,request["cwd"],placeholder=True)
                import_items(self.store,parent,request.get("history",[]))
        self.store.register(chat_id,request["cwd"],request.get("parentId"),request.get("sideChat",False),workspace_update=True)
        import_items(self.store,chat_id,request.get("history",[]))
        refs=self.store.metadata("references:"+chat_id) or []
        for block in request.get("input",[]):
            if block.get("type")=="text":
                refs.extend(resolve(r)[0] for r in REFERENCE.findall(block.get("text","")))
        self.store.metadata("references:"+chat_id,sorted(set(refs)))
        record,created=self.store.begin(request)
        if created:
            if self.store.metadata("cancel-native:"+chat_id+":"+request.get("nativeTurnId",request["turnId"])):
                self.store.finish(request["turnId"],"interrupted",{"reason":"Native cancellation arrived before dispatch"})
                record=self.store.turn(request["turnId"]);self.changed.set()
            else:
                session=self.sessions.setdefault(chat_id,Session(self,chat_id))
                task=asyncio.create_task(session.run(request));self.tasks[request["turnId"]]=task
                task.add_done_callback(lambda _:self.tasks.pop(request["turnId"],None))
        return {"turnId":record["id"],"status":record["status"],"created":created}

    def approve(self, approval_id, choice):
        row=self.store.db.execute("SELECT * FROM approvals WHERE id=?",(approval_id,)).fetchone()
        if not row:raise BridgeError("approval_missing", "Unknown approval")
        turn=self.store.turn(row["turn_id"])
        session=self.sessions.get(turn["chat_id"])
        future=session.permission_futures.get(approval_id) if session else None
        if row["status"]=="pending" and (not future or future.done()):
            raise BridgeError("approval_stale", "The backend permission request no longer exists")
        row,changed=self.store.decide(approval_id,choice)
        if changed:future.set_result(choice)
        self.changed.set()
        return {"accepted":True,"duplicate":not changed}

    async def cancel(self, turn_id):
        turn=self.store.turn(turn_id)
        if (session:=self.sessions.get(turn["chat_id"])) and session.active_turn==turn_id:await session.cancel()
        return {"status":self.store.turn(turn_id)["status"]}

    async def close(self):
        for session in self.sessions.values():
            with contextlib.suppress(Exception):await session.cancel()
        if self.tasks:
            _,pending=await asyncio.wait(list(self.tasks.values()),timeout=5)
            for task in pending:task.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
        for session in self.sessions.values():
            if session.acp:await session.acp.close()
