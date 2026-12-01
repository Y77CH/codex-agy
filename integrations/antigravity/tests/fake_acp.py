"""Protocol fixture only: no native chats, files, network, or credentials."""
import json
import os
import sys
import threading
import base64
import uuid

write_lock=threading.Lock()
model="gemini-4-neon"
effort="high"
mode="default"
session_cwd=None
session_id=None
bypass="--dangerously-skip-permissions" in sys.argv
pending={}
cancelled=threading.Event()

def send(value):
    with write_lock:print(json.dumps(value),flush=True)

def options():
    levels=["low","medium","high"]+(["xhigh"] if model.endswith("neon") else [])
    return [{"id":"model","currentValue":model,"options":[{"value":"gemini-4-neon"},{"value":"gemini-4-carbon"}]},
            {"id":"thought_level","currentValue":effort,"options":[{"value":v} for v in levels]},
            {"id":"mode","currentValue":mode,"options":[{"value":v} for v in ["default","accept-edits","auto","plan"]]}]

def prompt(request):
    text="\n".join(b.get("text","") for b in request["params"]["prompt"][1:])
    if "ASK_PERMISSION" in text or "ASK_COMMAND_PERMISSION" in text or ("MODE_COMMAND" in text and not (bypass or mode=="auto")):
        event=threading.Event();pending[900]=(event,{})
        tool={"toolCallId":"read-1","title":"Read fixture marker","kind":"read"}
        if "ASK_COMMAND_PERMISSION" in text or "MODE_COMMAND" in text:tool.update(kind="execute",rawInput={"command":"printf fixture"})
        if "NATIVE" in text or "MODE_COMMAND" in text:
            tool.update(name="run_command",title="printf fixture",rawInput={"CommandLine":"printf fixture","WaitMsBeforeAsync":5000,"toolSummary":"Print fixture"})
        if "CONFLICT" in text:tool["rawInput"]["CommandLine"]="a different command"
        if "NOT_EXECUTE" in text:tool["kind"]="read"
        if "HISTORY" in text:tool.update(name="mcp_codex-history_read_chat_history",title="Run mcp_codex-history_read_chat_history",kind="other",rawInput={"operation":"status","reference":"codex://threads/fixture?through=2464","toolSummary":"Check status of referenced codex thread"})
        choices=[{"optionId":"allow","kind":"allow_once","name":"Allow"},{"optionId":"deny","kind":"reject_once","name":"Deny"}]
        if "SCOPED" in text:choices.insert(1,{"optionId":"allow-always","kind":"allow_always","name":"Always allow"})
        send({"id":900,"method":"session/request_permission","params":{"sessionId":session_id, "toolCall":tool,"options":choices}})
        event.wait(60)
        outcome=pending.pop(900)[1].get("outcome",{})
        answer="allowed" if outcome.get("optionId")=="allow" else "denied"
        if outcome.get("optionId")=="allow-always":answer="allowed_always"
    elif "WAIT_FOR_CANCEL" in text:
        cancelled.wait(10);answer="cancelled"
    elif "ECHO_CONTEXT" in text:answer=request["params"]["prompt"][0]["text"]
    elif "ECHO_MODE" in text:answer=mode
    elif "ECHO_PERMISSIONS" in text:answer=json.dumps({"mode":mode,"skipPermissions":bypass,"pid":os.getpid()})
    elif "ECHO_WORKSPACE" in text:answer=json.dumps({"processCwd":os.getcwd(),"sessionCwd":session_cwd,"pid":os.getpid()})
    elif "MODE_COMMAND" in text:answer="allowed"
    elif "ECHO_IMAGE" in text:
        import base64
        images=[b for b in request["params"]["prompt"] if b.get("type")=="image"]
        data=base64.b64decode(images[0]["data"]) if images else b""
        answer="image-bytes-received" if data.startswith((b"\x89PNG",b"\xff\xd8\xff",b"RIFF")) else "image-missing:"+repr(data[:16])
    elif "NETWORK_FAILURE" in text:
        send({"method":"session/update","params":{"sessionId":session_id,"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"Partial progress."}}}})
        answer="\n⚠ There was a network issue connecting to the server, please try again.\n"
    elif "EXERCISE_PROGRESS" in text:
        for update in [
            {"sessionUpdate":"plan","entries":[{"content":"Read fixture","status":"in_progress","priority":"medium"}]},
            {"sessionUpdate":"tool_call","toolCallId":"fixture-read","title":"Read fixture","kind":"read","status":"in_progress","rawInput":{"path":"fixture.txt","toolSummary":"Read fixture contents"}},
            {"sessionUpdate":"tool_call_update","toolCallId":"fixture-read","status":"completed","content":[{"type":"content","content":{"type":"text","text":"fixture contents"}}]},
            {"sessionUpdate":"plan","entries":[{"content":"Read fixture","status":"completed","priority":"medium"}]}]:
            send({"method":"session/update","params":{"sessionId":session_id,"update":update}})
        answer="fixture progress done"
    else:answer=model+":"+effort
    if not cancelled.is_set():
        send({"method":"session/update","params":{"sessionId":session_id,"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":answer}}}})
    send({"id":request["id"],"result":{"stopReason":"cancelled" if cancelled.is_set() else "end_turn"}})

for line in sys.stdin:
    r=json.loads(line)
    if "method" not in r:
        if r.get("id") in pending:
            event,value=pending[r["id"]];value.update(r.get("result",{}));event.set()
        continue
    method=r["method"]
    if method=="initialize":result={"protocolVersion":1,"agentCapabilities":{"loadSession":True,"promptCapabilities":{"image":True}}}
    elif method in {"session/new","session/load"}:
        # Real AGY retains the saved workspace when loading a session. Encode
        # it in the fixture ID to model that across workers without disk state.
        session_id=r["params"].get("sessionId") or "fixture-session:"+uuid.uuid4().hex+":"+base64.b64encode(r["params"]["cwd"].encode()).decode()
        session_cwd=base64.b64decode(session_id.split(":",2)[2]).decode()
        if "--workspace-map" in sys.argv:
            from pathlib import Path
            mapping=Path(sys.argv[sys.argv.index("--workspace-map")+1])
            if mapping.exists():session_cwd=json.loads(mapping.read_text()).get(session_id,session_cwd)
        result={"sessionId":session_id,"configOptions":options()}
    elif method=="session/set_config_option":
        if r["params"]["configId"]=="model":model=r["params"]["value"];effort="high"
        elif r["params"]["configId"]=="thought_level":effort=r["params"]["value"]
        elif r["params"]["configId"]=="mode":mode=r["params"]["value"]
        result={"configOptions":options()}
    elif method=="session/prompt":
        cancelled.clear();threading.Thread(target=prompt,args=(r,),daemon=True).start();continue
    elif method=="session/cancel":
        cancelled.set()
        for event,_ in list(pending.values()):event.set()
        continue
    else:send({"id":r.get("id"),"error":{"code":-32601,"message":"Unknown fixture method"}});continue
    send({"id":r["id"],"result":result})
