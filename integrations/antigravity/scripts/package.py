"""Build an immutable, separately installable release directory. Never edits an app bundle."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from release_inputs import fingerprint

ROOT=Path(__file__).resolve().parents[1]
REPO=ROOT.parents[1]
def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--binary",type=Path,required=True)
    args=parser.parse_args()
    lock=json.loads((ROOT/"upstream.lock.json").read_text())
    binary=args.binary.resolve(strict=True)
    version=subprocess.check_output([str(binary),"--version"],text=True).strip()
    expected=lock["tag"].removeprefix("rust-v")
    if version!="codex-cli "+expected:raise SystemExit(f"Binary version {version!r} does not match pinned upstream")
    revision=subprocess.check_output(["git","rev-parse","HEAD"],cwd=REPO,text=True).strip()
    if subprocess.run(["git","merge-base","--is-ancestor",lock["commit"],revision],cwd=REPO).returncode:
        raise SystemExit("The fork does not descend from the pinned upstream release")
    runtime=fingerprint()
    assets=json.loads((ROOT/"runtime-assets.json").read_text())
    if assets["upstreamTag"]!=lock["tag"]:raise SystemExit("Runtime helper pin does not match upstream")
    for name,expected_hash in assets["files"].items():
        if Path(name).name!=name or digest(binary.parent/name)!=expected_hash:raise SystemExit("Runtime helper is missing or changed")
    for name in ["host-validation.json","live-host-validation.json"]:
        evidence=json.loads((ROOT/"artifacts"/name).read_text())
        if not evidence.get("passed") or evidence.get("binarySha256")!=digest(binary) or evidence.get("runtimeFingerprint")!=runtime:
            raise SystemExit(f"{name} does not validate this exact binary and runtime")
        if evidence.get("testIdsStillActive") or evidence.get("nativeCodexTestIdsStillActive") or evidence.get("nativeAgyTestIdsStillListed") or evidence.get("cleanupErrors"):
            raise SystemExit(f"Disposable chat cleanup is incomplete in {name}")
        if any(not item.get("deleted") for item in evidence.get("catalogSessionAudit",[])):
            raise SystemExit(f"Catalog probe cleanup is incomplete in {name}")
    build_id=f"1.0.0-{lock['commit'][:12]}-{digest(binary)[:12]}-{runtime[:8]}"
    dist=ROOT/"dist"/build_id
    if dist.exists():raise SystemExit(f"Release already exists: {dist}")
    staging=dist.with_name(dist.name+".staging")
    staging.mkdir(parents=True)
    try:
        (staging/"bin").mkdir()
        shutil.copy2(binary,staging/"bin/codex")
        for name in assets["files"]:shutil.copy2(binary.parent/name,staging/"bin"/name)
        shutil.copytree(ROOT/"src/codex_agy",staging/"lib/codex_agy",ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
        shutil.copy2(ROOT/"scripts/launcher.py",staging/"launcher.py")
        shutil.copy2(ROOT/"scripts/manage.py",staging/"manage.py")
        shutil.copy2(ROOT/"upstream.lock.json",staging/"upstream.lock.json")
        shutil.copy2(ROOT/"runtime-assets.json",staging/"runtime-assets.json")
        for name in ["LICENSE","NOTICE"]:
            if (REPO/name).exists():shutil.copy2(REPO/name,staging/name)
        shutil.copy2(ROOT/"README.md",staging/"README.md")
        if (ROOT/"docs").is_dir():shutil.copytree(ROOT/"docs",staging/"docs")
        (staging/"validation").mkdir()
        for name in ["host-validation.json","live-host-validation.json","python-tests.log","rust-catalog-tests.log"]:
            shutil.copy2(ROOT/"artifacts"/name,staging/"validation"/name)
        files={str(p.relative_to(staging)):digest(p) for p in staging.rglob("*") if p.is_file()}
        manifest={"buildId":build_id,"upstream":lock,"forkRevision":revision,"runtimeFingerprint":runtime,"pythonMinimum":"3.11","createdUnix":int(time.time()),"files":files}
        (staging/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
        staging.rename(dist)
    except BaseException:
        shutil.rmtree(staging,ignore_errors=True)
        raise
    print(dist)

if __name__=="__main__":main()
