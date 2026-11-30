"""Read-only inference checks using recorded disposable native sessions; cleans them in finally."""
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

async def main():
    evidence={"kind":"real ACP inference; no native Codex client yet","cases":[],"createdNativeTestIds":[]}
    out=ROOT/"artifacts/native-execution-validation.json"
    out.parent.mkdir(exist_ok=True)
    agy=str(Path.home()/".local/bin/agy")
    with tempfile.TemporaryDirectory(prefix="cagy-live-",dir="/tmp") as scratch:
        service=Service(Path(scratch),[agy,"acp","--stdio"])
        try:
            await service.start()
            for model,effort in [("agy-gemini-neon","low"),("agy-gemini-carbon","medium")]:
                marker="AGY_RELEASE_CHECK_"+uuid.uuid4().hex
                tid=str(uuid.uuid4())
                await service.dispatch("turn.start",{"threadId":"disposable-native-validation","turnId":tid,"cwd":scratch,
                    "model":model,"effort":effort,"input":[{"type":"text","text":f"This is a disposable integration verification. Reply with exactly {marker}. Do not use tools, read files, edit files, or take any other action."}]})
                cursor=0
                async with asyncio.timeout(180):
                    while True:
                        page=await service.dispatch("events",{"turnId":tid,"after":cursor,"waitMs":1000})
                        done=None
                        for event in page["data"]:
                            cursor=event["seq"]
                            if event["kind"]=="approval.requested":
                                await service.dispatch("approval.respond",{"approvalId":event["payload"]["approvalId"],"choice":"__cancel__"})
                                raise RuntimeError("Read-only echo unexpectedly requested a permission")
                            if event["kind"]=="turn.finished":done=event["payload"]
                        if done:
                            passed=done["status"]=="completed" and done.get("text","").strip()==marker
                            evidence["cases"].append({"model":model,"effort":effort,"passed":passed,"status":done["status"],"error":done.get("error")})
                            if not passed:raise RuntimeError(f"Native inference did not return the expected marker: {done}")
                            break
            evidence["passed"]=True
        except BaseException as error:
            evidence["passed"]=False;evidence["error"]=str(error)
            raise
        finally:
            ids=[r[0] for r in service.store.db.execute("SELECT native_id FROM chats WHERE native_id IS NOT NULL").fetchall()]
            evidence["createdNativeTestIds"]=ids
            # Record IDs before cleanup so a failed cleanup can always be resumed.
            out.write_text(json.dumps(evidence,indent=2)+"\n")
            await service.close()
            if ids:
                result=subprocess.run([agy,"conversations","clean","--yes",*ids],capture_output=True,text=True)
                evidence["cleanupExitCode"]=result.returncode
                listing=subprocess.run([agy,"conversations","list","--limit","0"],capture_output=True,text=True,check=True)
                evidence["testIdsStillListed"]=[i for i in ids if i in listing.stdout]
            out.write_text(json.dumps(evidence,indent=2)+"\n")
    print(json.dumps(evidence))

if __name__=="__main__":asyncio.run(main())
