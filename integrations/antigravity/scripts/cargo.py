"""Run upstream Cargo with the pinned, project-local toolchain."""
import os
import hashlib
import json
from pathlib import Path
import subprocess
import sys

root=Path(__file__).resolve().parents[1]
repo=root.parents[1]
lock=json.loads((root/"upstream.lock.json").read_text())
cargo_lock=repo/"codex-rs/Cargo.lock"
digest=hashlib.sha256(cargo_lock.read_bytes()).hexdigest()
if digest==lock["sourceCargoLockSha256"]:
    # The official tag stamps Cargo.toml but leaves workspace versions at 0.0.0
    # in Cargo.lock. Normalize only source-less workspace records, not dependencies.
    blocks=cargo_lock.read_text().split("[[package]]")
    version=lock["tag"].removeprefix("rust-v")
    blocks=[b.replace('version = "0.0.0"',f'version = "{version}"',1) if '\nsource = ' not in b else b for b in blocks]
    normalized="[[package]]".join(blocks)
    if hashlib.sha256(normalized.encode()).hexdigest()!=lock["normalizedCargoLockSha256"]:
        raise SystemExit("Unexpected upstream Cargo.lock normalization")
    cargo_lock.write_text(normalized)
elif digest!=lock["normalizedCargoLockSha256"]:
    raise SystemExit("Cargo.lock differs from both pinned versions; review dependency changes before building")
toolchain=Path(os.environ.get("CODEX_AGY_TOOLCHAIN",str(root/".toolchain"))).resolve()
env=dict(os.environ,CARGO_HOME=str(toolchain/"cargo"),RUSTUP_HOME=str(toolchain/"rustup"))
env["PATH"]=str(toolchain/"cargo/bin")+os.pathsep+env.get("PATH","")
raise SystemExit(subprocess.call([str(toolchain/"cargo/bin/cargo"),*sys.argv[1:]],cwd=repo/"codex-rs",env=env))
