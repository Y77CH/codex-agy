"""Remove this integration's incompatible literal REPL route, with a private backup.

ChatGPT supplies CODEX_APP_RUNTIME_CLI_PATH to its registered Node REPL.
Keep that inheritance and the desktop CODEX_CLI_PATH environment override.
This migration does not change a running host, launch agent, or conversation.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import tomllib


def repaired_config(text, managed_cli):
    original = tomllib.loads(text)
    server = original.get("mcp_servers", {}).get("node_repl", {})
    literal = server.get("env", {}).get("CODEX_CLI_PATH")
    if literal is None:
        return text
    if literal != str(managed_cli):
        raise RuntimeError("The REPL CLI override is not owned by codex-agy; it was not changed")
    if "CODEX_APP_RUNTIME_CLI_PATH" not in server.get("env_vars", []):
        raise RuntimeError("The registered app runtime inheritance is missing; no configuration was changed")
    expected = copy.deepcopy(original)
    del expected["mcp_servers"]["node_repl"]["env"]["CODEX_CLI_PATH"]
    lines = text.splitlines(keepends=True)
    in_env = False
    removed = 0
    result = []
    for line in lines:
        if re.match(r"^\s*\[", line):
            in_env = bool(re.fullmatch(r"\s*\[mcp_servers\.node_repl\.env\]\s*(?:#.*)?", line))
        if in_env and re.match(r"^\s*CODEX_CLI_PATH\s*=", line):
            if tomllib.loads(line) != {"CODEX_CLI_PATH": literal}:
                raise RuntimeError("Unexpected REPL override formatting; no configuration was changed")
            removed += 1
        else:
            result.append(line)
    updated = "".join(result)
    if removed != 1 or tomllib.loads(updated) != expected:
        raise RuntimeError("Could not isolate the one conflicting setting; no configuration was changed")
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path.home()/".codex/config.toml")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = args.config.resolve(strict=True)
    original = path.read_bytes()
    updated = repaired_config(original.decode(), Path.home()/".local/bin/codex-agy").encode()
    report = {"config": str(path), "changeNeeded": updated != original, "applied": False}
    if args.apply and updated != original:
        mode = stat.S_IMODE(path.stat().st_mode)
        fd, backup = tempfile.mkstemp(prefix=path.name+".before-codex-agy-local-work-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(original)
        fd, staged = tempfile.mkstemp(prefix=path.name+".codex-agy-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), mode)
            if path.read_bytes() != original:
                raise RuntimeError("Configuration changed during repair; retry after that edit completes")
            os.replace(staged, path)
        finally:
            Path(staged).unlink(missing_ok=True)
        report.update(applied=True, backup=backup,
                      beforeSha256=hashlib.sha256(original).hexdigest(),
                      afterSha256=hashlib.sha256(updated).hexdigest())
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
