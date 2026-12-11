"""Build the read-only Relate graph src/data/payrun.rl from src/data/seed.json (synthetic data).

    .venv/bin/python scripts/build_graph.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import relate

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "src" / "data" / "seed.json"
OUT = ROOT / "src" / "data" / "payrun.rl"


def build(seed: dict, out: Path) -> None:
    if out.exists():
        out.unlink()
    db = relate.Database(str(out))
    try:
        accounts = sorted({v["account"] for v in seed["vendors"]})
        for account in accounts:
            db.execute("CREATE (:BankAccount {id: $id})", {"id": account})
        for v in seed["vendors"]:
            db.execute("MATCH (a:BankAccount {id: $account}) "
                       "CREATE (:Vendor {id: $id, name: $name})-[:PAYS_TO]->(a)", v)
        for p in seed["past_invoices"]:
            db.execute("MATCH (v:Vendor {id: $vendor}) "
                       "CREATE (i:Invoice {id: $id, number: $number, amount: $amount, status: 'paid'})"
                       "-[:BILLED_BY]->(v) "
                       "CREATE (:Payment {id: $payment, paid: $paid, amount: $amount})-[:SETTLES]->(i)", p)
        for i in seed["invoices"]:
            db.execute("MATCH (v:Vendor {id: $vendor}) "
                       "CREATE (:Invoice {id: $id, number: $number, amount: $amount, due: $due, "
                       "status: 'approved'})-[:BILLED_BY]->(v)", i)
        for b in seed["batches"]:
            db.execute("CREATE (:Batch {id: $id, status: $status})", {"id": b["id"], "status": b["status"]})
            for invoice in b["invoices"]:
                db.execute("MATCH (i:Invoice {id: $invoice}), (b:Batch {id: $batch}) CREATE (i)-[:IN_BATCH]->(b)",
                           {"invoice": invoice, "batch": b["id"]})
        counts = {label: db.execute(f"MATCH (n:{label}) RETURN count(n) AS n").data[0]["n"]
                  for label in ("Vendor", "BankAccount", "Invoice", "Payment", "Batch")}
    finally:
        db.close()
    out.chmod(0o644)  # the container runs as a non-root user; Relate creates the file 0600
    print(f"wrote {out.relative_to(ROOT)}: {counts}")


if __name__ == "__main__":
    build(json.loads(SEED.read_text()), Path(sys.argv[1]) if len(sys.argv) > 1 else OUT)
