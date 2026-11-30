"""Stage the unchanged helper shipped with the exact matching ChatGPT release."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

ROOT=Path(__file__).resolve().parents[1]

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--binary",type=Path,required=True)
    parser.add_argument("--stock-cli",type=Path,default=Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"))
    args=parser.parse_args()
    lock=json.loads((ROOT/"upstream.lock.json").read_text())
    version=subprocess.check_output([str(args.stock_cli),"--version"],text=True).strip()
    if version!="codex-cli "+lock["tag"].removeprefix("rust-v"):raise SystemExit("The bundled runtime version does not match this build")
    source=args.stock_cli.resolve().parents[3]/"bin/codex-code-mode-host"
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    assets={"upstreamTag":lock["tag"],"files":{"codex-code-mode-host":digest},"origin":"Unmodified helper from the matching installed ChatGPT bundle"}
    path=ROOT/"runtime-assets.json"
    if path.exists() and json.loads(path.read_text())!=assets:raise SystemExit("The helper differs from the pinned runtime asset; review the new release before changing the pin")
    destination=args.binary.resolve(strict=True).parent/source.name
    shutil.copy2(source,destination)
    path.write_text(json.dumps(assets,indent=2)+"\n")
    print(destination)

if __name__=="__main__":main()
