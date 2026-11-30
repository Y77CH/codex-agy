"""Verify installed paths and launch-agent service, with exact-ID test cleanup."""
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import uuid

ROOT=Path(__file__).resolve().parents[1]
INSTALL=Path.home()/".local/share/codex-agy"
RELEASE=(INSTALL/"current").resolve(strict=True)
sys.path.insert(0,str(RELEASE/"lib"))
from codex_agy.native import AppServer
from codex_agy.service import request


async def main():
    wrapper=Path.home()/".local/bin/codex-agy"
    socket=str(INSTALL/"state/bridge.sock")
    settings=json.loads((INSTALL/"installation.json").read_text())
    report={"buildId":json.loads((RELEASE/"manifest.json").read_text())["buildId"],
            "passed":False,"nativeCodexIds":[],"nativeAgyIds":[],"cases":[]}
    def save():
        (ROOT/"artifacts/installed-validation.json").write_text(json.dumps(report,indent=2)+"\n")
    def passed(name):
        report["cases"].append(name);save();print(name,flush=True)
    executor_override=subprocess.check_output(["launchctl","getenv","CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH"],text=True).strip()
    assert executor_override==settings["stockCli"]==settings["managedExecutorCli"]
    report["localWorkExecutorOverride"]=executor_override
    passed("Installed settings reserve Local Work execution for the bundled CLI")
    with tempfile.TemporaryDirectory(prefix="cagy-installed-",dir="/tmp") as workspace:
        app=AppServer([str(wrapper),"app-server"],human_approval=True)
        try:
            report["serviceBefore"]=await request(socket,"hello")
            assert not report["serviceBefore"]["draining"]
            await app.start()
            models=(await app.call("model/list",{"limit":100,"includeHidden":False}))["data"]
            stock=AppServer([settings["stockCli"],"app-server"])
            try:
                await stock.start()
                original=(await stock.call("model/list",{"limit":100,"includeHidden":False}))["data"]
            finally:await stock.close()
            report["modelIds"]=[m["id"] for m in models]
            assert set(report["modelIds"])=={m["id"] for m in original}|{"agy-gemini-neon","agy-gemini-carbon"}
            passed("Installed launcher preserves the stock catalog and adds Neon/Carbon")
            thread=(await app.call("thread/start",{"model":"agy-gemini-neon","cwd":workspace,
                "approvalPolicy":"on-request","approvalsReviewer":"user","sandbox":"workspace-write"}))["thread"]["id"]
            report["nativeCodexIds"].append(thread);save()
            marker="INSTALLED_AGY_"+uuid.uuid4().hex
            async def turn(model,prompt):
                started=await app.call("turn/start",{"threadId":thread,"model":model,"effort":"low",
                    "input":[{"type":"text","text":prompt,"text_elements":[]}]})
                answers=[]
                async with asyncio.timeout(240):
                    while True:
                        event=await app.events.get();params=event.get("params",{})
                        if "id" in event:
                            if event["method"]=="item/commandExecution/requestApproval":reply={"decision":"decline"}
                            elif event["method"]=="item/tool/requestUserInput":reply={"answers":{}}
                            elif event["method"]=="mcpServer/elicitation/request":reply={"action":"cancel","content":None,"_meta":None}
                            else:raise RuntimeError("Unexpected request: "+event["method"])
                            await app.send({"id":event["id"],"result":reply})
                            raise RuntimeError("Installed read-only check unexpectedly requested approval")
                        if params.get("threadId")!=thread:continue
                        if event["method"]=="item/completed":
                            item=params["item"]
                            if item["type"]=="agentMessage" and item.get("phase")!="commentary":answers.append(item.get("text",""))
                        if event["method"]=="turn/completed" and params["turn"]["id"]==started["turn"]["id"]:
                            assert params["turn"]["status"]=="completed",params["turn"]
                            return "\n".join(answers).strip()
            assert await turn("agy-gemini-neon",f"Disposable installation check. Reply with exactly {marker}. Do not use tools or take any other action.")==marker
            passed("Installed launch-agent service executes Neon through the native host")
            assert await turn("agy-gemini-neon",f"Use only the read_chat_history MCP tool: reference codex://threads/{thread}, operation search, query {marker}. Then reply with exactly {marker}. Do not execute commands, read files, or edit anything.")==marker
            with sqlite3.connect(f"file:{INSTALL/'state/bridge.sqlite'}?mode=ro",uri=True) as db:
                automatic=db.execute("SELECT count(*) FROM events WHERE chat_id=? AND kind='approval.autoAllowed'",(thread,)).fetchone()[0]
                cards=db.execute("SELECT count(*) FROM approvals a JOIN turns t ON t.id=a.turn_id WHERE t.chat_id=?",(thread,)).fetchone()[0]
            assert automatic>0 and cards==0,(automatic,cards)
            passed("Installed AGY history read is preauthorized with no human approval card")
            assert await turn("gpt-6-astra","Reply with exactly the marker from my preceding message. Do not use tools or take any other action.")==marker
            passed("Installed host switches from AGY to original GPT inference")
            assert await turn("gpt-6-astra",f"Call read_chat_history with reference codex://threads/{thread}, operation search, query {marker}. Print the returned JSON in the tool execution using text(). Then reply with exactly {marker}. Do not execute commands, read files, or edit anything.")==marker
            # Verify the actual native tool return, not the model's assertion.
            transcript=(await app.call("thread/read",{"threadId":thread,"includeTurns":True}))["thread"]
            report["nativeToolTypes"]=sorted({item["type"] for turn in transcript.get("turns",[]) for item in turn.get("items",[])})
            # The dedicated live suite verifies the history RPC itself; here the
            # final transcript must also record completed code-mode execution.
            verified=False
            for _ in range(10):
                with sqlite3.connect(f"file:{INSTALL/'state/bridge.sqlite'}?mode=ro",uri=True) as db:
                    events=[json.loads(row[0]) for row in db.execute("SELECT payload FROM events WHERE chat_id=?",(thread,))]
                call_ids={item.get("call_id") for item in events if item.get("type") in {"function_call","custom_tool_call"} and "read_chat_history" in str(item.get("arguments",item.get("input","")))}
                verified=any(item.get("type") in {"function_call_output","custom_tool_call_output"} and item.get("call_id") in call_ids and marker in str(item.get("output")) and "seq" in str(item.get("output")) for item in events)
                if verified:break
                await asyncio.sleep(0.5)
            assert verified,"No successful persisted native history-tool execution"
            report["verifiedHistoryToolCallIds"]=sorted(call_ids)
            passed("Installed code-mode helper completes GPT history-tool execution")
        except BaseException as error:
            report["error"]=repr(error);save();raise
        finally:
            errors=[]
            with sqlite3.connect(f"file:{INSTALL/'state/bridge.sqlite'}?mode=ro",uri=True) as db:
                for tid in report["nativeCodexIds"]:
                    row=db.execute("SELECT native_id FROM chats WHERE id=?",(tid,)).fetchone()
                    if row and row[0]:report["nativeAgyIds"].append(row[0])
            save()
            for tid in report["nativeCodexIds"]:
                try:
                    await app.call("thread/archive",{"threadId":tid})
                    await request(socket,"chat.archive",{"threadId":tid})
                except Exception as error:errors.append(repr(error))
            try:
                active=(await app.call("thread/list",{"limit":100,"archived":False}))["data"]
                report["nativeCodexTestIdsStillActive"]=[r["id"] for r in active if r["id"] in report["nativeCodexIds"]]
            except Exception as error:errors.append(repr(error))
            await app.close()
            # Settled restart also closes the cached ACP process before deleting
            # its disposable native record. The manager refuses active work.
            result=await asyncio.to_thread(subprocess.run,[str(wrapper),"--agy-activate"],capture_output=True,text=True)
            if result.returncode:errors.append(result.stderr)
            for tid in report["nativeAgyIds"]:
                result=await asyncio.to_thread(subprocess.run,[settings["agy"],"conversations","clean","--yes",tid],capture_output=True,text=True)
                if result.returncode:errors.append(result.stderr)
            listing=await asyncio.to_thread(subprocess.check_output,[settings["agy"],"conversations","list","--limit","0"],text=True)
            report["nativeAgyTestIdsStillListed"]=[tid for tid in report["nativeAgyIds"] if tid in listing]
            with sqlite3.connect(f"file:{INSTALL/'state/bridge.sqlite'}?mode=ro",uri=True) as db:
                active=[r[0] for r in db.execute("SELECT id FROM chats WHERE archived=0")]
                audit=db.execute("SELECT value FROM metadata WHERE key='catalog-sessions'").fetchone()
            report["bridgeTestIdsStillActive"]=[tid for tid in report["nativeCodexIds"] if tid in active]
            report["catalogSessionAudit"]=json.loads(audit[0]) if audit else []
            report["cleanupErrors"]=errors;save()
        report["serviceAfter"]=await request(socket,"hello")
        assert report["serviceAfter"]["pid"]!=report["serviceBefore"]["pid"]
        assert not report["serviceAfter"]["draining"]
        baseline=json.loads((ROOT/"artifacts/install-baseline.json").read_text())
        report["stockCliUnchanged"]=hashlib.sha256(Path(settings["stockCli"]).read_bytes()).hexdigest()==baseline["stockCliSha256"]
        assert report["stockCliUnchanged"]
        assert not any(report[key] for key in ("cleanupErrors","nativeCodexTestIdsStillActive","nativeAgyTestIdsStillListed","bridgeTestIdsStillActive"))
        assert all(item["deleted"] for item in report["catalogSessionAudit"])
        passed("Settled service restart, original CLI checksum, and exact-ID cleanup verified")
        report["passed"]=True;save()
    print(json.dumps(report,indent=2))


if __name__=="__main__":asyncio.run(main())
