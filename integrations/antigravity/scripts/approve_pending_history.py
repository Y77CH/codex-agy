"""Apply the user's history-read preauthorization to cards from an older bridge.

Does not restart a worker, resend a prompt, or approve any other tool.
Run explicitly while upgrading a bridge that still has pending history cards.
"""
import asyncio
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from codex_agy.permissions import history_read_choice
from codex_agy.service import request


async def main():
    state = Path.home() / ".local/share/codex-agy/state"
    with sqlite3.connect(f"file:{state / 'bridge.sqlite'}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT a.id,a.backend_request FROM approvals a JOIN turns t ON a.turn_id=t.id "
                          "WHERE a.status='pending' AND t.status IN ('running','waitingOnApproval','dispatched')").fetchall()
    results = []
    for aid, payload in rows:
        choice = history_read_choice(json.loads(payload))
        if choice is None:
            continue
        result = await request(str(state / "bridge.sock"), "approval.respond", {"approvalId": aid, "choice": choice})
        results.append({"approvalId": aid, **result})
    print(json.dumps({"historyApprovals": results}))


if __name__ == "__main__":
    asyncio.run(main())
