"""Real native Codex/AGY acceptance; exact-ID cleanup, no blanket chat cleanup."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid
from release_inputs import fingerprint

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from codex_agy.native import AppServer
from codex_agy.service import Service

class ObservedService(Service):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs);self.history_reads=[]
    async def dispatch(self,method,params):
        result=await super().dispatch(method,params)
        if method=="history.read":self.history_reads.append((params["owner"],params.get("operation")))
        return result


async def main(binary):
    agy=str(Path.home()/".local/bin/agy")
    report={"binarySha256":hashlib.sha256(binary.read_bytes()).hexdigest(),"runtimeFingerprint":fingerprint(),"nativeCodexIds":[],"nativeAgyIds":[],"cases":[],"passed":False}
    evidence=ROOT/"artifacts/live-host-validation.json"
    def save():evidence.write_text(json.dumps(report,indent=2)+"\n")
    def passed(name,**extra):report["cases"].append({"name":name,"passed":True,**extra});save();print(name,flush=True)
    with tempfile.TemporaryDirectory(prefix="cagy-release-",dir="/tmp") as temporary:
        workspace=Path(temporary).resolve()/"workspace";workspace.mkdir()
        marker="NATIVE_AGY_"+uuid.uuid4().hex
        fixture=workspace/"verification-marker.txt";fixture.write_text(marker)
        bridge=ObservedService(Path(temporary)/"bridge",[agy,"acp","--stdio"])
        app=None
        try:
            await bridge.start();await bridge.engine.catalog(workspace,True)
            env=dict(os.environ,CODEX_AGY_SOCKET=str(bridge.socket),CODEX_AGY_CATALOG=str(bridge.store.directory/"catalog.json"))
            app=AppServer([str(binary),"app-server"],env=env,human_approval=True);await app.start()
            async def create(model):
                value=await app.call("thread/start",{"model":model,"cwd":str(workspace),"approvalPolicy":"on-request","approvalsReviewer":"user","sandbox":"workspace-write"})
                tid=value["thread"]["id"];report["nativeCodexIds"].append(tid);save()
                return tid
            async def turn(tid,prompt,model,effort,*,native_options=None,allowed_command=None):
                result=await app.call("turn/start",{"threadId":tid,"model":model,"effort":effort,"input":[{"type":"text","text":prompt,"text_elements":[]}],**(native_options or {})})
                target=result["turn"]["id"];answers=[];tool_count=0;tool_names=[]
                async with asyncio.timeout(240):
                    while True:
                        event=await app.events.get();params=event.get("params",{})
                        if "id" in event:
                            report["approvalProbe"]={"method":event["method"],"params":params};save()
                            if event["method"]=="item/commandExecution/requestApproval" and allowed_command:
                                pending=bridge.store.db.execute("SELECT a.backend_request FROM approvals a JOIN turns t ON t.id=a.turn_id WHERE t.chat_id=? AND a.status='pending'",(tid,)).fetchall()
                                actual=[json.loads(row[0]) for row in pending]
                                if len(actual)==1 and actual[0]["toolCall"]["rawInput"].get("CommandLine")==allowed_command and {o["kind"] for o in actual[0]["options"]}=={"allow_once","reject_once"}:
                                    await app.send({"id":event["id"],"result":{"decision":"accept"}})
                                    report["approvedReadOnlyCommands"]=report.get("approvedReadOnlyCommands",0)+1
                                    save();continue
                            if event["method"]=="item/commandExecution/requestApproval":reply={"decision":"decline"}
                            elif event["method"]=="mcpServer/elicitation/request":reply={"action":"cancel","content":None,"_meta":None}
                            elif event["method"]=="item/tool/requestUserInput":reply={"answers":{}}
                            else:raise RuntimeError("Unexpected native request: "+event["method"])
                            await app.send({"id":event["id"],"result":reply})
                            raise RuntimeError("Read-only validation unexpectedly required a human approval; no action was approved")
                        if params.get("threadId")!=tid:continue
                        if event["method"]=="item/completed":
                            item=params["item"]
                            if item["type"]=="agentMessage" and item.get("phase")!="commentary":answers.append(item.get("text",""))
                            elif item["type"] in {"mcpToolCall","dynamicToolCall","commandExecution","functionCall"}:
                                tool_count+=1;tool_names.append(str(item.get("tool") or item.get("command") or item.get("name") or ""))
                        if event["method"]=="turn/completed" and params["turn"]["id"]==target:
                            if params["turn"]["status"]!="completed":raise RuntimeError(str(params["turn"]))
                            report["lastToolNames"]=tool_names
                            return "\n".join(answers).strip(),tool_count
            tid=await create("agy-gemini-neon")
            answer,tools=await turn(tid,f"Disposable integration check. Reply with exactly {marker}. Do not use any tools or take any other action.","agy-gemini-neon","low")
            assert answer==marker,(answer,marker)
            assert tools==0,tools
            passed("Neon low streams through the native host with no tools")
            answer,_=await turn(tid,"Reply with exactly the marker from my previous message. Do not use tools or take any other action.","agy-gemini-carbon","medium")
            assert answer==marker,answer
            passed("Carbon medium preserves AGY session history across model switch")
            answer,tools=await turn(tid,f"Read only this disposable fixture file using a file-read tool: {fixture}. Reply with exactly its contents. Do not edit files or run any other action.","agy-gemini-neon","low")
            assert answer==marker,answer
            assert tools>0,"No native tool progress was observed"
            passed("Real AGY file-read tool progress and result reach native Codex",toolItems=tools)
            before_reads=len(bridge.history_reads)
            answer,tools=await turn(tid,f"Use the read_chat_history MCP tool to search this chat for the file-read result. Reference: codex://threads/{tid}; operation: search; query: {marker}. Then reply with exactly {marker}. Do not read files, execute commands, or edit anything.","agy-gemini-neon","low")
            assert answer==marker,answer
            assert tools>0 and len(bridge.history_reads)>before_reads,report["lastToolNames"]
            allowed=bridge.store.db.execute("SELECT count(*) FROM events WHERE chat_id=? AND kind='approval.autoAllowed'",(tid,)).fetchone()[0]
            assert allowed>0,"History read did not exercise the preauthorization policy"
            passed("Real AGY history read completes without a human card",automaticHistoryApprovals=allowed)
            answer,_=await turn(tid,"Reply with exactly the marker already shown in this chat. Do not use tools or take any other action.","gpt-6-astra","low")
            assert answer==marker,answer
            passed("Real GPT authentication and inference retain the AGY transcript")
            before_reads=len(bridge.history_reads)
            answer,tools=await turn(tid,f"Call read_chat_history with reference codex://threads/{tid}, operation search, and query {marker}. Then reply with exactly {marker}. Do not read files, execute commands, or edit anything.","gpt-6-astra","low")
            assert answer==marker,answer
            assert len(bridge.history_reads)>before_reads,"GPT did not call the bridge history reader"
            assert bridge.history_reads[-1]==(tid,"search")
            passed("Real GPT invokes the shared detailed-history reader")
            answer,_=await turn(tid,"Reply with exactly the marker already shown in this chat. Do not use tools or take any other action.","agy-gemini-carbon","low")
            assert answer==marker,answer
            passed("Real GPT to AGY same-chat handoff")
            ask={"approvalPolicy":"on-request","approvalsReviewer":"user","sandboxPolicy":{"type":"workspaceWrite"}}
            automatic={**ask,"approvalsReviewer":"auto_review"}
            full={"approvalPolicy":"never","approvalsReviewer":"user","sandboxPolicy":{"type":"dangerFullAccess"}}
            command_prompt="In this disposable verification workspace, use run_command to execute exactly pwd once, then reply with only the command's output. Do not run any other commands or use other tools."
            snapshots=[]
            for label,settings,expected_mode,skip in [("ask",ask,"accept-edits",False),("auto",automatic,"auto",False),("full",full,"default",True),("ask-after-full",ask,"accept-edits",False)]:
                approvals_before=report.get("approvedReadOnlyCommands",0)
                answer,tools=await turn(tid,command_prompt,"agy-gemini-neon","low",native_options=settings,allowed_command="pwd")
                assert Path(answer).resolve()==workspace.resolve(),(label,answer)
                assert tools>0,(label,"No actual command tool execution")
                session=bridge.engine.sessions[tid]
                mode=next(o["currentValue"] for o in session.config["configOptions"] if o["id"]=="mode")
                approvals=report.get("approvedReadOnlyCommands",0)-approvals_before
                snapshot={"label":label,"agyMode":mode,"skipPermissions":session.bypass_permissions,"pid":session.acp.process.pid,"nativeSessionId":session.native_id,"commandApprovals":approvals}
                snapshots.append(snapshot);report["permissionSnapshots"]=snapshots;save()
                assert mode==expected_mode and session.bypass_permissions==skip,snapshot
                if label in {"ask","ask-after-full"}:assert approvals==1,snapshot
                if label=="full":assert approvals==0,snapshot
                passed("Real AGY permission mapping and native command card: "+label)
            assert len({s["nativeSessionId"] for s in snapshots})==1,snapshots
            assert snapshots[1]["pid"]!=snapshots[2]["pid"]!=snapshots[3]["pid"],snapshots
            passed("Real Full access downgrade preserves AGY history and restores native command approval")
            moved=Path(temporary).resolve()/"moved-workspace";moved.mkdir()
            before=bridge.store.chat(tid)
            previous_pid=bridge.engine.sessions[tid].acp.process.pid
            answer,_=await turn(tid,
                "This is a disposable workspace-move check. Run exactly `pwd` once. Reply with the marker from our earlier messages, then the command's output on a new line. Do not edit files or run other commands.",
                "agy-gemini-neon","low",native_options={"cwd":str(moved),"approvalPolicy":"on-request","approvalsReviewer":"user","sandboxPolicy":{"type":"workspaceWrite"}},allowed_command="pwd")
            assert marker in answer and str(moved) in answer,answer
            session=bridge.engine.sessions[tid]
            assert session.native_id==before["native_id"]
            assert session.acp.process.pid!=previous_pid
            assert session.acp.cwd==str(moved)
            assert bridge.store.chat(tid)["cwd"]==str(moved)
            completed_tools=[json.loads(r[0]) for r in bridge.store.db.execute("SELECT payload FROM events WHERE chat_id=? AND kind='tool_call_update'",(tid,))]
            assert any(str(moved) in json.dumps(tool.get("content",[])) and tool.get("status")=="completed" for tool in completed_tools),completed_tools
            passed("Real workspace move preserves the same AGY session and conversation history",cwd=str(moved),nativeSessionId=session.native_id)
            answer,_=await turn(tid,"Run exactly `pwd` once. Reply with the earlier marker, then the command output on a new line. Do not edit files or run other commands.",
                "agy-gemini-neon","low",native_options={"cwd":str(workspace)},allowed_command="pwd")
            assert marker in answer and str(workspace) in answer,answer
            assert bridge.engine.sessions[tid].native_id==before["native_id"]
            passed("Returning to the original workspace preserves the same AGY session")
            report["passed"]=True
        except BaseException as error:
            report["error"]=repr(error);save();raise
        finally:
            report["historyReadCount"]=len(bridge.history_reads)
            report["catalogSessionAudit"]=bridge.store.metadata("catalog-sessions") or []
            report["nativeAgyIds"]=[r[0] for r in bridge.store.db.execute("SELECT native_id FROM chats WHERE native_id IS NOT NULL")]
            save()
            if app:
                archived=[]
                for tid in report["nativeCodexIds"]:
                    try:await app.call("thread/archive",{"threadId":tid});archived.append(tid)
                    except Exception as error:report.setdefault("cleanupErrors",[]).append(str(error))
                report["archivedNativeCodexIds"]=archived
                try:
                    active=await app.call("thread/list",{"limit":100,"archived":False})
                    report["nativeCodexTestIdsStillActive"]=[r["id"] for r in active["data"] if r["id"] in report["nativeCodexIds"]]
                except Exception as error:report.setdefault("cleanupErrors",[]).append(str(error))
                await app.close()
            await bridge.close()
            if report["nativeAgyIds"]:
                removed=subprocess.run([agy,"conversations","clean","--yes",*report["nativeAgyIds"]],capture_output=True,text=True)
                report["nativeAgyCleanupExitCode"]=removed.returncode
                listing=subprocess.check_output([agy,"conversations","list","--limit","0"],text=True)
                report["nativeAgyTestIdsStillListed"]=[tid for tid in report["nativeAgyIds"] if tid in listing]
            save()
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--binary",type=Path,required=True)
    args=parser.parse_args();asyncio.run(main(args.binary.resolve(strict=True)))
