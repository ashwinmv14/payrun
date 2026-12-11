"""The PayRun graph: a read-only Relate (Neo4j's embedded graph database) `.rl` file in the image.

`scripts/build_graph.py` builds `data/payrun.rl` from `data/seed.json` (synthetic):

    (:Vendor {id, name})-[:PAYS_TO]->(:BankAccount {id})
    (:Invoice {id, number, amount, due, status})-[:BILLED_BY]->(:Vendor)
    (:Payment {id, paid, amount})-[:SETTLES]->(:Invoice {status: 'paid'})      past payments
    (:Invoice)-[:IN_BATCH]->(:Batch {id, status})

The agent never writes it. Relate opens a local file only, and Nasiko runs agents on a read-only
root filesystem, so each query opens a scratch copy (system temp dir, else /dev/shm), as the base
repo did for its graph.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import relate

DATA = Path(__file__).resolve().parent / "data"
GRAPH_FILE = DATA / "payrun.rl"
SEED_FILE = DATA / "seed.json"
MEMORY_SCRATCH = "/dev/shm"

# (a) duplicate: same vendor and amount as an already-paid invoice with the same or a similar
# number (one starts with the other), or the invoice itself already settled.
DUPLICATE = (
    "MATCH (i:Invoice {status: 'approved'})-[:BILLED_BY]->(v:Vendor)<-[:BILLED_BY]-(p:Invoice)"
    "<-[:SETTLES]-(pay:Payment) "
    "WHERE i.id <> p.id AND i.amount = p.amount "
    "AND (i.number STARTS WITH p.number OR p.number STARTS WITH i.number) "
    "RETURN i.id AS invoice, p.number AS other, pay.id AS payment, pay.paid AS paid"
)
ALREADY_PAID = (
    "MATCH (i:Invoice {status: 'approved'})<-[:SETTLES]-(pay:Payment) "
    "RETURN i.id AS invoice, pay.id AS payment, pay.paid AS paid"
)
# (b) the vendor's bank account is also another vendor's.
SHARED_ACCOUNT = (
    "MATCH (i:Invoice {status: 'approved'})-[:BILLED_BY]->(v:Vendor)-[:PAYS_TO]->(a:BankAccount)"
    "<-[:PAYS_TO]-(o:Vendor) WHERE o.id <> v.id "
    "RETURN i.id AS invoice, v.name AS vendor, o.name AS other, a.id AS account"
)
# (c) the invoice is already in another open batch.
OTHER_BATCH = (
    "MATCH (i:Invoice {status: 'approved'})-[:IN_BATCH]->(b:Batch {status: 'open'}) "
    "RETURN i.id AS invoice, b.id AS batch"
)
APPROVED = (
    "MATCH (i:Invoice {status: 'approved'})-[:BILLED_BY]->(v:Vendor)-[:PAYS_TO]->(a:BankAccount) "
    "RETURN i.id AS id, i.number AS number, i.amount AS amount, i.due AS due, v.id AS vendor_id, "
    "v.name AS vendor, a.id AS account ORDER BY i.id"
)


def scratch_dir() -> str | None:
    """Where the graph is opened: the system temp dir when there is one, else /dev/shm."""
    try:
        return tempfile.gettempdir()
    except FileNotFoundError:
        return MEMORY_SCRATCH


@contextmanager
def _open(path: Path = GRAPH_FILE) -> Iterator[relate.Database]:
    """A Relate handle on a scratch copy of the read-only graph file."""
    if not path.exists():
        raise FileNotFoundError(f"graph file missing: {path} (run scripts/build_graph.py)")
    with tempfile.TemporaryDirectory(dir=scratch_dir()) as folder:
        copy = Path(folder) / "graph.rl"
        shutil.copyfile(path, copy)
        db = relate.Database(str(copy))
        try:
            yield db
        finally:
            db.close()


def approved_invoices(path: Path = GRAPH_FILE) -> list[dict]:
    with _open(path) as db:
        return list(db.execute(APPROVED).data)


def checks(path: Path = GRAPH_FILE) -> dict[str, list[str]]:
    """{invoice id: [reasons]} for every approved invoice that must be held, not paid."""
    holds: dict[str, list[str]] = {}

    def flag(invoice: str, reason: str) -> None:
        holds.setdefault(invoice, [])
        if reason not in holds[invoice]:
            holds[invoice].append(reason)

    with _open(path) as db:
        for row in db.execute(DUPLICATE).data:
            flag(row["invoice"], f"duplicate of already-paid invoice {row['other']} "
                                 f"({row['payment']}, {row['paid']}): same vendor and amount")
        for row in db.execute(ALREADY_PAID).data:
            flag(row["invoice"], f"already paid ({row['payment']}, {row['paid']})")
        for row in db.execute(SHARED_ACCOUNT).data:
            flag(row["invoice"], f"vendor {row['vendor']} shares bank account {row['account']} "
                                 f"with {row['other']}")
        for row in db.execute(OTHER_BATCH).data:
            flag(row["invoice"], f"already in open batch {row['batch']}")
    return holds
