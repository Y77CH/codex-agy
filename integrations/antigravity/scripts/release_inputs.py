"""Fingerprint the bridge, launcher and actual Codex source used by validation."""
import hashlib
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[1]
REPO=ROOT.parents[1]

def fingerprint():
    names=subprocess.check_output(["git","ls-files","-z","--cached","--others","--exclude-standard","--","codex-rs"],cwd=REPO).decode().split("\0")
    source_paths={REPO/name for name in names if name and Path(name).suffix in {".rs",".toml",".lock"} and (REPO/name).is_file()}
    paths=[*sorted(source_paths),*sorted((ROOT/"src/codex_agy").glob("*.py")),
           ROOT/"scripts/launcher.py",ROOT/"scripts/manage.py",ROOT/"upstream.lock.json",ROOT/"runtime-assets.json"]
    digest=hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(REPO).as_posix().encode());digest.update(b"\0");digest.update(path.read_bytes())
    return digest.hexdigest()
