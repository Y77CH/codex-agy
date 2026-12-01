"""Exercise the real custom app-server with fake ACP and a local Responses API fixture."""
import argparse
import asyncio
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import uuid
from release_inputs import fingerprint

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from codex_agy.native import AppServer, NativeHistory
from codex_agy.service import Service

class Responses(BaseHTTPRequestHandler):
    calls=[]
    def log_message(self,*args):pass
    def do_GET(self):
        self.send_response(404);self.end_headers()
    def do_POST(self):
        body=self.rfile.read(int(self.headers["Content-Length"]))
        request=json.loads(body)
        self.calls.append(request)
        message={"type":"message","id":"msg_"+uuid.uuid4().hex,"role":"assistant","phase":"final_answer","content":[{"type":"output_text","text":"GPT_NATIVE_ROUTE"}]}
        rid="resp_"+uuid.uuid4().hex
        events=[{"type":"response.created","response":{"id":rid}},
            {"type":"response.output_item.done","item":message},
            {"type":"response.completed","response":{"id":rid,"usage":{"input_tokens":10,"output_tokens":4,"total_tokens":14}}}]
        wire="".join("data: "+json.dumps(event)+"\n\n" for event in events).encode()
        self.send_response(200);self.send_header("Content-Type","text/event-stream");self.send_header("Content-Length",str(len(wire)));self.end_headers();self.wfile.write(wire)

async def main(binary):
    report={"binary":str(binary),"binarySha256":hashlib.sha256(binary.read_bytes()).hexdigest(),"runtimeFingerprint":fingerprint(),"cases":[],"createdNativeCodexIds":[],"realAgyChatsCreated":False}
    evidence=ROOT/"artifacts/host-validation.json"
    evidence.parent.mkdir(parents=True,exist_ok=True)
    def save():evidence.write_text(json.dumps(report,indent=2)+"\n")
    def passed(name,**details):report["cases"].append({"name":name,"passed":True,**details});save();print(name,flush=True)
    server=ThreadingHTTPServer(("127.0.0.1",0),Responses)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    app=None;bridge=None
    with tempfile.TemporaryDirectory(prefix="cagy-host-",dir="/tmp") as temporary:
        scratch=Path(temporary);native_home=scratch/"codex";native_home.mkdir();workspace=scratch/"workspace";workspace.mkdir()
        (native_home/"config.toml").write_text(f'''model_provider = "fixture"
model = "gpt-6-astra"
[model_providers.fixture]
name = "Local protocol validation"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
''')
        bridge=Service(scratch/"bridge",[sys.executable,str(ROOT/"tests/fake_acp.py")])
        try:
            await bridge.start();await bridge.engine.catalog(workspace,True)
            env=dict(os.environ,CODEX_HOME=str(native_home),CODEX_AGY_SOCKET=str(bridge.socket),CODEX_AGY_CATALOG=str(bridge.store.directory/"catalog.json"),CODEX_AGY_LAUNCHER="/fixture/codex-agy",NO_PROXY="127.0.0.1,localhost")
            for key in ["OPENAI_API_KEY","CODEX_API_KEY"]:env.pop(key,None)
            stock=AppServer(["/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex","app-server"],env=env)
            try:
                await stock.start();original=await stock.call("model/list",{"limit":100,"includeHidden":False})
            finally:await stock.close()
            app=AppServer([str(binary),"app-server"],env=env,human_approval=True);await app.start()
            models=await app.call("model/list",{"limit":100,"includeHidden":False})
            original_ids={m["id"] for m in original["data"]};ids={m["id"] for m in models["data"]}
            assert ids==original_ids|{"agy-gemini-neon","agy-gemini-carbon"},(ids,original_ids)
            assert [m["id"] for m in original["data"] if m["isDefault"]]==[m["id"] for m in models["data"] if m["isDefault"]]
            passed("unified catalog preserves stock models and default",stockCount=len(original_ids))

            # Repeat the desktop's registration across host restarts. A one-off
            # config-file cleanup would pass once and then regress on startup.
            import tomllib
            repl={"command":"/usr/bin/true","enabled":False,
                  "env_vars":["PATH","CODEX_APP_RUNTIME_CLI_PATH"],
                  "env":{"CODEX_CLI_PATH":"/fixture/codex-agy","KEEP":"unchanged"}}
            for _ in range(2):
                await app.call("config/batchWrite",{"edits":[{"keyPath":"mcp_servers.node_repl","value":repl,"mergeStrategy":"upsert"}],"reloadUserConfig":False})
                disk=tomllib.loads((native_home/"config.toml").read_text())["mcp_servers"]["node_repl"]
                assert disk["env"]=={"KEEP":"unchanged"},disk
                assert disk["env_vars"]==repl["env_vars"]
                await app.close();app=AppServer([str(binary),"app-server"],env=env,human_approval=True);await app.start()
            passed("desktop REPL registration survives repeated writes and host restarts")
            await app.call("config/value/write",{"keyPath":"mcp_servers.node_repl.env.CODEX_CLI_PATH","value":"/unmanaged/cli","mergeStrategy":"replace"})
            disk=tomllib.loads((native_home/"config.toml").read_text())["mcp_servers"]["node_repl"]
            assert disk["env"]["CODEX_CLI_PATH"]=="/unmanaged/cli"
            await app.call("config/value/write",{"keyPath":"mcp_servers.node_repl","value":None,"mergeStrategy":"replace"})
            passed("unrelated REPL overrides are preserved")

            async def create(model,parent=None,**overrides):
                method="thread/fork" if parent else "thread/start"
                params={"model":model,"modelProvider":"fixture","cwd":str(workspace),"approvalPolicy":"on-request","approvalsReviewer":"user","sandbox":"workspace-write"}
                params.update(overrides)
                if parent:params["threadId"]=parent
                result=await app.call(method,params)
                tid=result["thread"]["id"];report["createdNativeCodexIds"].append(tid);save()
                return tid

            async def finish(thread_id,turn_id,*,approval_choice="allow",interrupt=False):
                seen=[]
                async with asyncio.timeout(90):
                    if interrupt:
                        for _ in range(200):
                            row=bridge.store.db.execute("SELECT status FROM turns WHERE chat_id=? ORDER BY created DESC LIMIT 1",(thread_id,)).fetchone()
                            if row and row[0]=="running":break
                            await asyncio.sleep(.02)
                        await app.call("turn/interrupt",{"threadId":thread_id,"turnId":turn_id})
                    while True:
                        event=await app.events.get();params=event.get("params",{})
                        if "id" in event:
                            if event["method"]=="item/commandExecution/requestApproval":
                                assert "printf fixture" in str(params),params
                                reply={"decision":"accept" if approval_choice=="allow" else "decline"}
                            elif event["method"]=="mcpServer/elicitation/request":
                                request=params;meta=request["_meta"]
                                if "history" in meta.get("tool_name","") or "choice" in request["requestedSchema"]["properties"]:
                                    report.setdefault("toolApprovalExamples",{})["scoped" if "choice" in request["requestedSchema"]["properties"] else "history"]=params;save()
                                assert params["serverName"]=="antigravity" and request["mode"]=="form",params
                                assert meta["approvals_reviewer"]=="user" and "persist" not in meta,meta
                                schema=request["requestedSchema"]
                                simple=meta.get("codex_approval_kind")=="mcp_tool_call"
                                if simple:
                                    assert schema["properties"]=={},schema
                                else:
                                    assert schema["required"]==["choice"],schema
                                reply={"action":"decline" if approval_choice=="deny" else "cancel" if approval_choice=="cancel" else "accept","content":None,"_meta":None}
                                if approval_choice=="persist":reply["_meta"]={"persist":"always"}
                                if not simple and reply["action"]=="accept":reply["content"]={"choice":"allow-always" if approval_choice=="always" else "unknown" if approval_choice=="invalid" else "allow"}
                            elif event["method"]=="item/tool/requestUserInput":
                                questions=params["questions"]
                                reply={"answers":{q["id"]:{"answers":[q["options"][
                                    (1 if approval_choice=="ack" else 0) if q["id"]=="agy_recovery" else (0 if approval_choice=="allow" else 1)
                                ]["label"]]} for q in questions}}
                            else:raise AssertionError(f"Unexpected server request: {event['method']}")
                            await app.send({"id":event["id"],"result":reply})
                            seen.append(event)
                        elif params.get("threadId")==thread_id:
                            seen.append(event)
                            if event["method"]=="turn/completed" and params["turn"]["id"]==turn_id:return params["turn"],seen

            async def turn(tid,text,model=None,effort=None,native_options=None,**options):
                params={"threadId":tid,"input":[{"type":"text","text":text,"text_elements":[]}]}
                if model:params["model"]=model
                if effort:params["effort"]=effort
                params.update(native_options or {})
                response=await app.call("turn/start",params)
                result,events=await finish(tid,response["turn"]["id"],**options)
                if not options.get("interrupt"):assert result["status"]=="completed",result
                answers=[e["params"]["item"].get("text","") for e in events if e["method"]=="item/completed" and e["params"]["item"]["type"]=="agentMessage"]
                return "\n".join(answers),events,result

            root=await create("agy-gemini-neon")
            text,events,_=await turn(root,"hello",effort="xhigh")
            assert text=="gemini-4-neon:xhigh",text
            assert not Responses.calls
            assert any(e["method"]=="item/agentMessage/delta" for e in events)
            passed("native AGY streaming and exact Neon effort; no GPT request")
            for mode in ["plan","default"]:
                value=await app.call("turn/start",{"threadId":root,"input":[{"type":"text","text":"ECHO_MODE","text_elements":[]}],
                    "collaborationMode":{"mode":mode,"settings":{"model":"agy-gemini-neon","reasoning_effort":"low","developer_instructions":None}}})
                outcome,events=await finish(root,value["turn"]["id"])
                assert outcome["status"]=="completed",outcome
                expected="plan" if mode=="plan" else "accept-edits"
                assert any(e["method"]=="item/completed" and e["params"]["item"].get("text")==expected for e in events)
            passed("native Plan mode round-trip restores AGY permission mode")
            import base64
            png=workspace/"fixture.png"
            import struct,zlib
            def chunk(kind,data):return struct.pack(">I",len(data))+kind+data+struct.pack(">I",zlib.crc32(kind+data))
            png.write_bytes(b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",2,2,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(b"\0"+b"\xff\0\0"*2+b"\0"+b"\xff\0\0"*2))+chunk(b"IEND",b""))
            value=await app.call("turn/start",{"threadId":root,"input":[{"type":"text","text":"ECHO_IMAGE","text_elements":[]},{"type":"localImage","path":str(png)}]})
            outcome,events=await finish(root,value["turn"]["id"])
            assert outcome["status"]=="completed",outcome
            assert any(e["method"]=="item/completed" and e["params"]["item"].get("text")=="image-bytes-received" for e in events),events
            passed("native image attachments reach ACP as image bytes")
            text,_,_=await turn(root,"second","agy-gemini-carbon","low")
            assert text=="gemini-4-carbon:low",text
            passed("same-chat Carbon model and effort switch")
            gpt_model=next(m for m in original_ids if m.startswith("gpt-6"))
            text,_,_=await turn(root,"Verify native GPT routing",gpt_model,"high")
            assert text=="GPT_NATIVE_ROUTE",text
            assert Responses.calls[-1]["model"]==gpt_model
            assert "gemini-4-carbon:low" in json.dumps(Responses.calls[-1])
            passed("AGY to GPT handoff uses original Responses client")
            text,_,_=await turn(root,"ECHO_CONTEXT","agy-gemini-neon","low")
            assert "GPT_NATIVE_ROUTE" in text,text
            passed("GPT to AGY handoff retains native messages")
            text,events,_=await turn(root,"EXERCISE_PROGRESS")
            assert text=="fixture progress done",text
            assert any(e["method"]=="item/completed" and e["params"]["item"]["type"]=="dynamicToolCall" for e in events),events
            assert any(e["method"]=="turn/plan/updated" for e in events),[e["method"] for e in events]
            cards=[e["params"]["item"] for e in events if e["method"]=="item/completed" and e["params"]["item"]["type"]=="dynamicToolCall"]
            assert cards[0]["tool"]=="Read fixture contents",cards
            assert cards[0]["contentItems"]==[{"type":"inputText","text":"fixture contents"}],cards
            assert not any(e["method"]=="item/tool/call" for e in events),events
            history=(await app.call("thread/read",{"threadId":root,"includeTurns":True}))["thread"]
            saved=[i for t in history["turns"] for i in t["items"] if i["id"].startswith("agy-tool-")]
            assert saved and all(i["type"]=="dynamicToolCall" for i in saved),saved
            passed("AGY activity is not an MCP source in live events or saved history and never requests client execution")
            value=await app.call("turn/start",{"threadId":root,"input":[{"type":"text","text":"NETWORK_FAILURE","text_elements":[]}]})
            outcome,events=await finish(root,value["turn"]["id"])
            assert outcome["status"]=="failed",outcome
            answers=[e["params"]["item"].get("text","") for e in events if e["method"]=="item/completed" and e["params"]["item"]["type"]=="agentMessage"]
            assert answers==["Partial progress."],answers
            assert any(e["method"]=="error" and "lost its connection" in str(e) for e in events),events
            passed("AGY network failure is a native error, preserving partial text without false success")
            original_dispatch=bridge.dispatch
            failures=0
            async def disconnect_once(method,params):
                nonlocal failures
                if method=="events" and failures==0:
                    failures+=1
                    from codex_agy.errors import BridgeError
                    raise BridgeError("disconnected","Disposable connection failure")
                return await original_dispatch(method,params)
            bridge.dispatch=disconnect_once
            dispatches_before=bridge.store.db.execute("SELECT count(*) FROM events WHERE kind='turn.running'").fetchone()[0]
            try:
                text,events,_=await turn(root,"hello after reconnect")
                assert failures==1
                assert bridge.store.db.execute("SELECT count(*) FROM events WHERE kind='turn.running'").fetchone()[0]==dispatches_before+1
                assert any(e["method"]=="error" and e["params"].get("willRetry") for e in events),events
            finally:bridge.dispatch=original_dispatch
            passed("Bridge event reconnect uses native retry status without resubmitting the prompt")
            for prompt,method in [("ASK_PERMISSION","mcpServer/elicitation/request"),("ASK_COMMAND_PERMISSION","item/commandExecution/requestApproval"),
                                  ("ASK_COMMAND_PERMISSION_NATIVE","item/commandExecution/requestApproval"),
                                  ("ASK_COMMAND_PERMISSION_CONFLICT","mcpServer/elicitation/request"),
                                  ("ASK_COMMAND_PERMISSION_NOT_EXECUTE","mcpServer/elicitation/request")]:
                text,events,_=await turn(root,prompt)
                assert text=="allowed",text
                assert any(e["method"]==method for e in events)
                assert not any(e["method"] in ({"item/tool/requestUserInput","item/commandExecution/requestApproval","mcpServer/elicitation/request"}-{method}) for e in events)
                passed("native permission: "+prompt+" → "+method)
            text,events,_=await turn(root,"ASK_PERMISSION_HISTORY")
            assert text=="allowed" and not any("id" in e for e in events),events
            passed("dedicated history read is preauthorized without a native approval request")
            for prompt,choice,expected in [("ASK_PERMISSION","cancel","denied"),("ASK_PERMISSION","persist","denied"),
                                          ("ASK_PERMISSION_SCOPED","always","allowed_always"),("ASK_PERMISSION_SCOPED","invalid","denied")]:
                text,events,_=await turn(root,prompt,approval_choice=choice)
                assert text==expected,text
                assert any(e["method"]=="mcpServer/elicitation/request" for e in events)
                assert not any(e["method"]=="item/tool/requestUserInput" for e in events)
                passed("native tool permission scope: "+choice)
            permissions=await create("agy-gemini-neon")
            ask_settings={"approvalPolicy":"on-request","approvalsReviewer":"user","sandboxPolicy":{"type":"workspaceWrite"}}
            auto_settings={**ask_settings,"approvalsReviewer":"auto_review"}
            full_settings={"approvalPolicy":"never","approvalsReviewer":"user","sandboxPolicy":{"type":"dangerFullAccess"}}
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options=ask_settings)
            asked=json.loads(text);assert asked["mode"]=="accept-edits" and not asked["skipPermissions"],asked
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options=auto_settings)
            automatic=json.loads(text);assert automatic["mode"]=="auto" and not automatic["skipPermissions"],automatic
            passed("native Ask for approval and Approve for me select AGY accept-edits and auto")
            # Any request AGY still emits in auto mode must reach the human card,
            # without invoking Codex's separate reviewer or the GPT fixture.
            gpt_calls=len(Responses.calls)
            text,events,_=await turn(permissions,"ASK_COMMAND_PERMISSION_NATIVE")
            assert text=="allowed" and any(e["method"]=="item/commandExecution/requestApproval" for e in events)
            assert len(Responses.calls)==gpt_calls
            passed("AGY residual auto-mode command approval stays human with no second reviewer")
            text,events,_=await turn(permissions,"ASK_PERMISSION_HISTORY")
            assert text=="allowed" and not any("id" in e for e in events),events
            assert len(Responses.calls)==gpt_calls
            passed("AGY history permission is preauthorized in auto mode without a second reviewer")
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options=full_settings)
            full=json.loads(text);assert full["skipPermissions"] and full["pid"]!=automatic["pid"],full
            native_id=bridge.store.chat(permissions)["native_id"]
            text,_,_=await turn(root,"ECHO_PERMISSIONS")
            other=json.loads(text);assert other["mode"]=="accept-edits" and not other["skipPermissions"],other
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options={"collaborationMode":{"mode":"plan","settings":{"model":"agy-gemini-neon","reasoning_effort":"low","developer_instructions":None}}})
            planned=json.loads(text);assert planned["mode"]=="plan" and not planned["skipPermissions"],planned
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options={"collaborationMode":{"mode":"default","settings":{"model":"agy-gemini-neon","reasoning_effort":"low","developer_instructions":None}}})
            restored=json.loads(text);assert restored["skipPermissions"],restored
            passed("native Full access is isolated per chat and suspended during Plan mode")
            text,_,_=await turn(permissions,"ECHO_PERMISSIONS",native_options=ask_settings)
            downgraded=json.loads(text);assert downgraded["mode"]=="accept-edits" and not downgraded["skipPermissions"],downgraded
            assert downgraded["pid"]!=restored["pid"] and bridge.store.chat(permissions)["native_id"]==native_id
            text,events,_=await turn(permissions,"MODE_COMMAND",approval_choice="deny")
            assert text=="denied" and any(e["method"]=="item/commandExecution/requestApproval" for e in events)
            passed("native Full access downgrade reloads the same session and restores human approval")
            for denied in [{"approvalPolicy":"never","sandbox":"workspace-write"},{"sandbox":"read-only"}]:
                restricted=await create("agy-gemini-neon",**denied)
                value=await app.call("turn/start",{"threadId":restricted,"input":[{"type":"text","text":"ECHO_PERMISSIONS","text_elements":[]}]})
                result,_=await finish(restricted,value["turn"]["id"])
                assert result["status"]=="failed",result
                assert bridge.store.db.execute("SELECT COUNT(*) FROM turns WHERE chat_id=?",(restricted,)).fetchone()[0]==0
            passed("restricted never-approve and read-only profiles fail before AGY dispatch")
            text,_,_=await turn(root,"ASK_PERMISSION",approval_choice="deny")
            assert text=="denied",text
            passed("native permission rejection reaches AGY")
            _,_,result=await turn(root,"WAIT_FOR_CANCEL",interrupt=True)
            assert result["status"]=="interrupted",result
            assert (await bridge.dispatch("chat.status",{"threadId":root}))["status"]=="interrupted"
            passed("native cancellation waits for backend result")
            await turn(root,"Parent remains GPT",gpt_model,"high")
            side=await create("agy-gemini-carbon",root)
            text,_,_=await turn(side,"ECHO_CONTEXT",effort="low")
            assert '"sideChat": true' in text,text
            assert bridge.store.chat(side)["parent_id"]==root
            assert "GPT_NATIVE_ROUTE" in text,text
            passed("GPT main and AGY side preserve lineage and inherited messages")
            parent=await create("agy-gemini-carbon")
            await turn(parent,"AGY parent",effort="low")
            gpt_side=await create(gpt_model,parent)
            text,_,_=await turn(gpt_side,"GPT side",effort="high")
            assert text=="GPT_NATIVE_ROUTE"
            assert "gemini-4-carbon:low" in json.dumps(Responses.calls[-1])
            text,_,_=await turn(parent,"AGY parent continues",effort="low")
            assert text=="gemini-4-carbon:low",text
            passed("AGY main and GPT side keep independent engine selection")
            # A hard host crash leaves the independent ACP operation alive. A
            # cold resume must recover the same native turn and pending approval.
            recover=await create("agy-gemini-neon")
            response=await app.call("turn/start",{"threadId":recover,"input":[{"type":"text","text":"ASK_PERMISSION","text_elements":[]}]})
            recover_turn=response["turn"]["id"]
            async with asyncio.timeout(15):
                while True:
                    event=await app.events.get()
                    if event.get("method")=="mcpServer/elicitation/request" and event.get("params",{}).get("threadId")==recover:break
            old_count=bridge.store.db.execute("SELECT count(*) FROM turns WHERE chat_id=?",(recover,)).fetchone()[0]
            app.process.kill();await app.process.wait();await app.close()
            app=AppServer([str(binary),"app-server"],env=env,human_approval=True);await app.start()
            await app.call("thread/resume",{"threadId":recover})
            recovered,events=await finish(recover,recover_turn)
            assert recovered["status"]=="completed",recovered
            assert bridge.store.db.execute("SELECT count(*) FROM turns WHERE chat_id=?",(recover,)).fetchone()[0]==old_count
            assert any(e["method"]=="mcpServer/elicitation/request" for e in events)
            passed("hard host restart reattaches the same approval and turn without replay")
            dead_approval=await create("agy-gemini-neon")
            value=await app.call("turn/start",{"threadId":dead_approval,"input":[{"type":"text","text":"ASK_PERMISSION","text_elements":[]}]})
            async with asyncio.timeout(15):
                while True:
                    event=await app.events.get()
                    if event.get("method")=="mcpServer/elicitation/request" and event.get("params",{}).get("threadId")==dead_approval:break
            bridge.engine.sessions[dead_approval].acp.process.kill()
            async with asyncio.timeout(10):
                failed,_=await finish(dead_approval,value["turn"]["id"])
            assert failed["status"]=="failed",failed
            # Resolve only the fixture's known no-effects failure for cleanup.
            old=(await bridge.dispatch("chat.status",{"threadId":dead_approval}))["turnId"]
            await bridge.dispatch("turn.resolveUncertain",{"turnId":old,"acknowledgeNoReplay":True})
            passed("backend failure dismisses a pending native approval without a stale click")
            crash=await create("agy-gemini-neon")
            value=await app.call("turn/start",{"threadId":crash,"input":[{"type":"text","text":"WAIT_FOR_CANCEL","text_elements":[]}]})
            for _ in range(200):
                if (session:=bridge.engine.sessions.get(crash)) and session.streaming:break
                await asyncio.sleep(.02)
            bridge.engine.sessions[crash].acp.process.kill()
            failed,_=await finish(crash,value["turn"]["id"])
            assert failed["status"]=="failed",failed
            count=len(Responses.calls)
            value=await app.call("turn/start",{"threadId":crash,"model":gpt_model,"input":[{"type":"text","text":"A new request","text_elements":[]}]})
            stopped,_=await finish(crash,value["turn"]["id"])
            assert stopped["status"]=="interrupted",stopped
            assert len(Responses.calls)==count
            value=await app.call("turn/start",{"threadId":crash,"model":gpt_model,"input":[{"type":"text","text":"Only this new request","text_elements":[]}]})
            acknowledged,_=await finish(crash,value["turn"]["id"],approval_choice="ack")
            assert acknowledged["status"]=="completed",acknowledged
            assert len(Responses.calls)==count+1
            assert bridge.store.db.execute("SELECT count(*) FROM turns WHERE chat_id=?",(crash,)).fetchone()[0]==1
            passed("unknown AGY outcome blocks GPT until explicit no-replay reconciliation")
            await app.close();app=AppServer([str(binary),"app-server"],env=env,human_approval=True);await app.start()
            history=await app.call("thread/read",{"threadId":root,"includeTurns":True})
            assert "gemini-4-neon:xhigh" in json.dumps(history)
            assert "GPT_NATIVE_ROUTE" in json.dumps(history)
            passed("native transcript survives app-server restart")
            resumed=await app.call("thread/resume",{"threadId":parent})
            assert resumed["model"]=="agy-gemini-carbon",resumed["model"]
            passed("native model selection survives a cold resume")
            # Use a separate bridge store to prove old, unmirrored chat links can
            # be read through the public native API without resuming execution.
            from codex_agy.store import Store
            from codex_agy.history import handoff
            external=Store(scratch/"history-reader")
            try:
                external.register("reader",workspace)
                native=NativeHistory(Path(stock.command[0]),external,env=env)
                await native.refresh(root,"reader")
                messages=handoff(external,root)["messages"]
                assert any("GPT_NATIVE_ROUTE" in m["text"] for m in messages),messages
                assert any("gemini-4-neon:xhigh" in m["text"] for m in messages),messages
                passed("linked historical chat read via public native pagination without execution")
                # Refreshing an already mirrored chat used to duplicate every
                # user message under its separate native UI identity.
                from codex_agy.history import read
                before=handoff(bridge.store,root)["messages"]
                reader=NativeHistory(Path(stock.command[0]),bridge.store,env=env)
                await reader.refresh(root,root)
                after=handoff(bridge.store,root)["messages"]
                before_user=[m["text"] for m in before if m["role"]=="user"]
                after_user=[m["text"] for m in after if m["role"]=="user"]
                assert before_user==after_user,(len(before_user),len(after_user))
                assert read(bridge.store,root,{"reference":parent,"operation":"messages"})["data"]
                passed("native history refresh deduplicates UI/raw messages and permits cross-chat inspection")
            finally:external.close()
            report["passed"]=True
        except BaseException as error:
            report["passed"]=False;report["error"]=repr(error);save();raise
        finally:
            if app:
                cleanup=[]
                for tid in report["createdNativeCodexIds"]:
                    try:
                        await app.call("thread/archive",{"threadId":tid});cleanup.append(tid)
                    except Exception as error:report.setdefault("cleanupErrors",[]).append({"threadId":tid,"error":str(error)})
                report["archivedNativeCodexIds"]=cleanup
                try:
                    active=await app.call("thread/list",{"limit":100,"archived":False})
                    report["testIdsStillActive"]=[t["id"] for t in active["data"] if t["id"] in report["createdNativeCodexIds"]]
                except Exception as error:report["cleanupVerificationError"]=str(error)
                await app.close()
            if bridge:await bridge.close()
            save()
    server.shutdown();server.server_close()

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--binary",type=Path,required=True)
    args=parser.parse_args();asyncio.run(main(args.binary.resolve(strict=True)))
