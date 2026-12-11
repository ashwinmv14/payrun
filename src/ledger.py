"""The run ledger: which process ran each step, on which attempt, and whether a side effect was a
dedup hit. It is the evidence, kept outside the workflow history (the earlier local test showed the
history does not reveal a re-run), in the platform's agent-state store (store.py).

Each finished step appends one entry with a versioned write, so two writers never overwrite each
other. `boot` is new on every process start (the pod name alone is not enough: Kubernetes reuses it).
"""

from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from store import Kv, update

BOOT = uuid.uuid4().hex[:6]


def host() -> str:
    return os.environ.get("HOSTNAME") or socket.gethostname()


def key(job_id: str) -> str:
    return f"ledger/{job_id}"


def empty() -> dict:
    return {"entries": []}


async def open_job(kv: Kv, job_id: str) -> None:
    await update(kv, key(job_id), lambda value: value or empty(), None)


async def read(kv: Kv, job_id: str) -> dict:
    row = await kv.get(key(job_id))
    return row[0] if row else empty()


def now() -> str:
    """UTC with milliseconds, so recovery times can be measured from the ledger alone."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


async def record(kv: Kv, job_id: str, entry: dict) -> None:
    full = {"boot": BOOT, "host": host(), "at": now(), **entry}
    await update(kv, key(job_id), lambda value: {**(value or empty()),
                                                "entries": [*(value or empty())["entries"], full]}, None)


def render(ledger: dict) -> str:
    """The ledger as a table for the chat."""
    lines = ["| # | Time (UTC) | Step | Pod (process) | Attempt | Resumed after restart | Dedup hit | Result |",
             "|---|---|---|---|---|---|---|---|"]
    for n, e in enumerate(ledger["entries"], 1):
        lines.append(f"| {n} | {e.get('at', '')[11:23]} | {e['step']} | {e['host']} ({e['boot']}) | {e.get('attempt', 1)} | "
                     f"{'yes' if e.get('resumed') else ''} | {'yes' if e.get('dedup_hit') else ''} | "
                     f"{e.get('result', '')} |")
    return "\n".join(lines)


@dataclass(frozen=True)
class Resumed:
    """How a run's steps split across a restart: what the first process finished, what ran after."""

    before: tuple[str, ...]
    after: tuple[str, ...]
    old_process: str
    new_process: str


def resumed_split(ledger: dict, run_id: str | None = None) -> Resumed | None:
    entries = [e for e in ledger["entries"] if run_id is None or e.get("run_id") == run_id]
    if not entries:
        return None
    first = entries[0]["boot"]
    later = [e for e in entries if e["boot"] != first]
    if not later:
        return None
    before = tuple(e["step"] for e in entries if e["boot"] == first)
    return Resumed(before, tuple(e["step"] for e in later), first, later[0]["boot"])
