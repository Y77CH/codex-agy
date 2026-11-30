"""Real AGY permission transitions using only pwd in a disposable workspace."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from codex_agy.service import Service
from release_inputs import fingerprint


async def main():
    report={"passed":False,"runtimeFingerprint":fingerprint(),"cases":[],"nativeAgyIds":[]}
    output=ROOT/"artifacts/backend-permissions-validation.json"
    def save():output.write_text(json.dumps(report,indent=2)+"\n")
    agy=str(Path.home()/".local/bin/agy")
    with tempfile.TemporaryDirectory(prefix="cagy-permissions-",dir="/tmp") as temporary:
        workspace=Path(temporary)/"workspace";workspace.mkdir()
        service=Service(Path(temporary)/"bridge",[agy,"acp","--stdio"])
        await service.start()
        try:
            for label,permission in [("ask","ask"),("auto","auto"),("full","full"),("ask-after-full","ask")]:
                turn=str(uuid.uuid4());after=0;approvals=0;tools=0;commands=[]
                await service.dispatch("turn.start",{"threadId":"permission-backend-test","turnId":turn,"cwd":str(workspace),
                    "model":"agy-gemini-neon","effort":"low","permissionMode":permission,
                    "input":[{"type":"text","text":"Disposable integration check. Use run_command to execute exactly pwd once and reply with only its output. Do not run other commands or use other tools."}]})
                async with asyncio.timeout(180):
                    done=None
                    while done is None:
                        page=await service.dispatch("events",{"turnId":turn,"after":after,"waitMs":1000})
                        for event in page["data"]:
                            after=event["seq"];payload=event["payload"]
                            if event["kind"]=="approval.requested":
                                request=payload["request"];tool=request["toolCall"]
                                allowed=next((o for o in request["options"] if o["kind"]=="allow_once"),None)
                                if tool.get("kind")=="execute" and tool.get("rawInput",{}).get("CommandLine")=="pwd" and allowed:
                                    approvals+=1
                                    await service.dispatch("approval.respond",{"approvalId":payload["approvalId"],"choice":allowed["optionId"]})
                                else:
                                    await service.dispatch("approval.respond",{"approvalId":payload["approvalId"],"choice":"__cancel__"})
                                    raise RuntimeError("Unexpected permission request: no action approved")
                            if event["kind"]=="tool_call":
                                tools+=1;commands.append(payload.get("rawInput",{}).get("CommandLine"))
                            if event["kind"]=="turn.finished":done=payload
                    assert done["status"]=="completed",done
                    assert Path(done["text"].strip()).resolve()==workspace.resolve(),done
                session=service.engine.sessions["permission-backend-test"]
                mode=next(o["currentValue"] for o in session.config["configOptions"] if o["id"]=="mode")
                record={"label":label,"mode":mode,"skipPermissions":session.bypass_permissions,"pid":session.acp.process.pid,
                        "nativeSessionId":session.native_id,"approvals":approvals,"tools":tools,"commands":commands}
                report["cases"].append(record);save();print(json.dumps(record),flush=True)
                assert tools>0 and "pwd" in commands,record
                assert mode=={"ask":"accept-edits","auto":"auto","full":"default"}[permission],record
                assert session.bypass_permissions==(permission=="full"),record
                if permission=="full":assert approvals==0,record
            assert len({r["nativeSessionId"] for r in report["cases"]})==1
            assert report["cases"][-1]["approvals"]==report["cases"][0]["approvals"]
            report["passed"]=True
        except BaseException as error:
            report["error"]=repr(error);save();raise
        finally:
            report["nativeAgyIds"]=[r[0] for r in service.store.db.execute("SELECT native_id FROM chats WHERE native_id IS NOT NULL")]
            save();await service.close()
            if report["nativeAgyIds"]:
                result=subprocess.run([agy,"conversations","clean","--yes",*report["nativeAgyIds"]],capture_output=True,text=True)
                report["cleanupExitCode"]=result.returncode
                listing=subprocess.check_output([agy,"conversations","list","--limit","0"],text=True)
                report["nativeAgyTestIdsStillListed"]=[tid for tid in report["nativeAgyIds"] if tid in listing]
            save()


if __name__=="__main__":asyncio.run(main())
