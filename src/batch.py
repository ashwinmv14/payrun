"""The PayRun executor agent: accepts a batch once, pays each invoice once, reports.

A message is one batch from the coordinator (handoff.py): JSON with batch_id (the coordinator's
Diagrid instance id), coordinator_instance_id and the approved invoices.

- First time a batch_id arrives: the batch record `batch/<batch_id>` is created with If-Match 0 (a
  create that only one writer can win), and the batch run starts:

      START → pay:INV-001 → … → pay:INV-020 → remit:INV-001 → … → remit:INV-020 → report → END

  one durable activity per invoice (durable mode: workflow instance `exec-<batch_id>`). The run is
  started, not awaited: the reply is the batch status at once.
- Any later message with the same batch_id (the coordinator re-sending after a restart, or polling
  for the result) finds the record and only answers with the batch's status; the run is never
  started twice. If the run is not there (this process restarted in process mode, or the pod died
  between accepting and scheduling), it is started again under the same id; the bank's idempotency
  keys (batch_id + invoice) keep that from paying anything twice.
- `report` reads every invoice's account back from the bank into the batch record and marks it
  done; the coordinator's next poll gets the statement and the executor's ledger.

EXACTLY_ONCE=off (crash sweep only) turns the accept guard off as well: every send is a new batch run.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

import bank
import handoff
import ledger
import steps
from graph import (
    DEPS_KEY,
    INVOICE_IDS,
    Outcome,
    PayRunAgent,
    PayState,
    _invoice_node,
    _portable,
    _step_node,
    node_name,
    user_words,
)
from store import Kv, KvConflict, incr

log = logging.getLogger("payrun.batch")

STEPS = (*(f"pay:{i}" for i in INVOICE_IDS), *(f"remit:{i}" for i in INVOICE_IDS), "report")


class BatchState(PayState, total=False):
    payments: dict
    remits: dict
    failed: dict
    report: dict


def build_batch_graph(turn_deps: Callable[[RunnableConfig], Any]) -> StateGraph:
    graph = StateGraph(BatchState)
    for invoice in INVOICE_IDS:
        graph.add_node(node_name(f"pay:{invoice}"),
                       _invoice_node(f"pay:{invoice}", invoice, steps.pay(invoice), _in_batch, turn_deps))
        graph.add_node(node_name(f"remit:{invoice}"),
                       _invoice_node(f"remit:{invoice}", invoice, steps.remit(invoice), _was_paid, turn_deps))
    graph.add_node("report", _step_node("report", steps.report, turn_deps))
    graph.add_edge(START, node_name(STEPS[0]))
    for current, following in pairwise(STEPS):
        graph.add_edge(node_name(current), node_name(following))
    graph.add_edge("report", END)
    return graph


def _in_batch(state: dict, invoice: str) -> bool:
    return any(i["id"] == invoice for i in state.get("invoices") or [])


def _was_paid(state: dict, invoice: str) -> bool:
    return invoice in (state.get("payments") or {})


class BatchAgent(PayRunAgent):
    ROLE = steps.EXECUTOR

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._local: dict[str, asyncio.Task] = {}

    @staticmethod
    def _build(turn_deps: Callable[[RunnableConfig], Any]) -> StateGraph:
        return build_batch_graph(turn_deps)

    async def answer(self, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        try:
            batch = json.loads(user_words(text))
            if batch.get("type") == handoff.PAID_LOOKUP_TYPE:
                paid = {}
                for iid in batch.get("invoices") or []:
                    other = await bank.paid_elsewhere(deps.kv, iid)
                    if other is not None:
                        paid[iid] = other
                return Outcome(json.dumps({"batch_id": batch.get("batch_id"), "paid": paid}))
            if batch.get("type") != handoff.BATCH_TYPE or not batch.get("batch_id"):
                raise ValueError("not a batch")
        except (ValueError, AttributeError):
            return Outcome(json.dumps({"batch_id": None, "error": "expected a payrun.batch JSON message"}))
        batch_id = batch["batch_id"]
        guarded = bank.exactly_once()
        accepts = await self._accepts(deps.kv, batch_id)
        run_id = f"exec-{batch_id}" if guarded else f"exec-{batch_id}-{accepts + 1}"
        record = {"batch_id": batch_id, "coordinator_instance_id": batch.get("coordinator_instance_id", ""),
                  "executor_instance_id": run_id, "invoices": batch["invoices"], "status": "running",
                  "accepted_by": ledger.BOOT, "accepted_at": datetime.now(UTC).isoformat()}
        try:
            await deps.kv.put(steps.batch_key(batch_id), record, if_match=0 if guarded else None)
        except KvConflict:
            await incr(deps.kv, f"batch_repeats/{batch_id}")
            existing = (await deps.kv.get(steps.batch_key(batch_id)))[0]
            if existing["status"] != "done":
                await self._ensure_running(existing, deps)
            return Outcome(json.dumps(await self.status(batch_id, deps.kv)))
        await incr(deps.kv, f"batch_accepts/{batch_id}")
        log.info("accepted batch %s (%d invoices) as run %s", batch_id, len(batch["invoices"]), run_id)
        await self._start(record, deps)
        return Outcome(json.dumps(await self.status(batch_id, deps.kv)))

    @staticmethod
    async def _accepts(kv: Kv, batch_id: str) -> int:
        row = await kv.get(f"batch_accepts/{batch_id}")
        return row[0] if row else 0

    async def _start(self, record: dict, deps: steps.Deps) -> None:
        run_id = record["executor_instance_id"]
        values = {"phase": "batch", "job_id": record["batch_id"], "batch_id": record["batch_id"],
                  "coordinator_instance_id": record["coordinator_instance_id"],
                  "executor_instance_id": run_id, "invoices": record["invoices"], "run_id": run_id}
        run_deps = replace(deps, run_id=run_id, start_boot=ledger.BOOT, durable=self._durable is not None,
                           role=self.ROLE)
        if self._durable is None:
            task = asyncio.create_task(self._graph.ainvoke(values, {"configurable": {DEPS_KEY: run_deps}}))
        else:
            task = asyncio.create_task(self._durable.run(values, record["batch_id"], _portable(run_deps), run_id))
        task.add_done_callback(lambda t, b=record["batch_id"]: _log_failure(b, t))
        self._local[record["batch_id"]] = task

    async def _ensure_running(self, record: dict, deps: steps.Deps) -> None:
        """Start the batch's run again if it is not there (same run id; the bank dedups)."""
        batch_id = record["batch_id"]
        if self._durable is not None:
            if await self._durable.exists(record["executor_instance_id"]):
                return
        else:
            task = self._local.get(batch_id)
            if task is not None and not (task.done() and task.exception() is not None):
                return
        log.warning("batch %s accepted but its run %s is not running here: starting it again",
                    batch_id, record["executor_instance_id"])
        await self._start(record, deps)

    async def status(self, batch_id: str, kv: Kv) -> dict:
        row = await kv.get(steps.batch_key(batch_id))
        record = row[0] if row else {}
        entries = (await ledger.read(kv, batch_id))["entries"]
        repeats = await kv.get(f"batch_repeats/{batch_id}")
        return {"batch_id": batch_id, "status": record.get("status", "unknown"),
                "executor_instance_id": record.get("executor_instance_id", ""),
                "coordinator_instance_id": record.get("coordinator_instance_id", ""),
                "accepted_count": await self._accepts(kv, batch_id),
                "repeat_count": repeats[0] if repeats else 0,
                "dedup_hits": sum(1 for e in entries if e.get("dedup_hit")),
                "exactly_once": bank.exactly_once(),
                "result": record.get("result"),
                "ledger": entries if record.get("status") == "done" else []}

    async def collect(self, context_id: str, kv: Kv) -> Outcome | None:
        return None  # every executor reply is immediate; nothing to collect


def _log_failure(batch_id: str, task: asyncio.Task) -> None:
    if task.cancelled():
        return
    if task.exception() is not None:
        log.error("batch %s run failed here: %r (the coordinator keeps polling; a repeat send restarts it)",
                  batch_id, task.exception())
