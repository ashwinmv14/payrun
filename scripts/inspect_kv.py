"""Snapshot what the local state stores say about every batch, from the stores themselves (not from
the agents' replies): batch accepted count, repeat sends, payments and remittances per invoice,
dedup hits and attempts in the executor ledger, handoff send attempts and failures recorded by
the coordinator. (Runs saved before 2026-12-11 20:35 UTC used one key, coordinator_handoff_sends.)

    .venv/bin/python scripts/inspect_kv.py <label>     → runs/<utc>-<label>-kv.json
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KV = ROOT / "runs" / "kv"


def rows(path: Path, prefix: str) -> dict:
    if not path.exists():
        return {}
    db = sqlite3.connect(path)
    try:
        return {k: json.loads(v) for k, v in db.execute("SELECT k, v FROM kv WHERE k LIKE ?", (prefix + "%",))}
    finally:
        db.close()


def main(label: str) -> None:
    ex, co = KV / "executor-kv.sqlite", KV / "coordinator-kv.sqlite"
    out = {"label": label, "at": datetime.now(UTC).isoformat(), "batches": {}}
    for key, record in rows(ex, "batch/").items():
        batch_id = key.split("/", 1)[1]
        bank = rows(ex, f"bank/{batch_id}/")
        mail = rows(ex, f"outbox/{batch_id}/")
        entries = rows(ex, f"ledger/{batch_id}").get(f"ledger/{batch_id}", {}).get("entries", [])
        out["batches"][batch_id] = {
            "status": record["status"],
            "batch_accepted_count": rows(ex, f"batch_accepts/{batch_id}").get(f"batch_accepts/{batch_id}", 0),
            "repeat_sends": rows(ex, f"batch_repeats/{batch_id}").get(f"batch_repeats/{batch_id}", 0),
            "coordinator_handoff_send_attempts": rows(co, f"handoff_attempts/{batch_id}").get(f"handoff_attempts/{batch_id}", 0),
            "coordinator_handoff_send_failures": rows(co, f"handoff_failures/{batch_id}").get(f"handoff_failures/{batch_id}", 0),
            "payments_per_invoice": {k.rsplit("/", 1)[1]: len(v["transfers"]) for k, v in sorted(bank.items())},
            "remits_per_invoice": {k.rsplit("/", 1)[1]: len(v["emails"]) for k, v in sorted(mail.items())},
            "paid_cents": sum(t["amount"] for v in bank.values() for t in v["transfers"]),
            "dedup_hits": [e["step"] for e in entries if e.get("dedup_hit")],
            "steps_run_more_than_once": [(e["step"], e["attempt"]) for e in entries if e.get("attempt", 1) > 1],
            "executor_processes": sorted({e["boot"] for e in entries}),
        }
    path = ROOT / "runs" / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{label}-kv.json"
    path.write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=1))
    print("saved", path.relative_to(ROOT))


if __name__ == "__main__":
    main(sys.argv[1])
