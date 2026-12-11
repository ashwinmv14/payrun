"""The PayRun coordinator's LangGraph and the conversation around it (structure from the base repo).

One job takes two runs, with a human approval between them:

    run 1   START → route → select → check → propose → END        then ask: approve / cancel
    run 2   START → route → handoff → reconcile → END

`handoff` sends the batch to the executor agent (batch.py) over A2A with batch_id = run 2's Diagrid
instance id, and waits for its report; the executor pays each invoice as its own activity.
Every node is a Dapr workflow activity in durable mode (durable.py).

The graph runs one of two ways:
- in process (no Catalyst settings): plain `ainvoke`, the turn's clients ride in the config.
- durably: the config carries only JSON (model, traceparent, today, run id, starting process) and
  each node builds its own LLM and state-store clients from the environment.

Per conversation (A2A contextId) a job record in the platform store says where the job stands:
`awaiting_approval` (with what run 2 needs) or `pending` (a run that started and has not delivered).
A pending record means the pod died mid-run: the next message delivers what Catalyst finished on
the new pod and starts nothing new, whatever the message says.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any, Protocol, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

import bank
import graphdb
import ledger
import prompts
import steps
from nasiko_hitl import question_metadata
from store import Kv

log = logging.getLogger("payrun.graph")

INVOICE_IDS = tuple(i["id"] for i in json.loads(graphdb.SEED_FILE.read_text())["invoices"])
PART_ONE = ("select", "check", "propose")
PART_TWO = ("handoff", "reconcile")
START_PHASE, APPROVED_PHASE = "start", "approved"
AWAITING_APPROVAL, DONE = "awaiting_approval", "done"

DEPS_KEY = "payrun_deps"      # in-process run: the steps.Deps object itself
PORTABLE_KEY = "payrun_turn"  # durable run: JSON only, the node rebuilds its clients

COMPLETED, RUNNING, GONE = "completed", "running", "gone"
_PLATFORM_LINE = re.compile(r"^\s*current date and time:.*$", re.IGNORECASE | re.MULTILINE)
_CURRENT_MESSAGE = "Current message:"


class PayState(TypedDict, total=False):
    phase: str
    job_id: str
    invoices: list[dict]
    holds: dict
    to_pay: list[str]
    summary: str
    summary_source: str
    batch_id: str
    coordinator_instance_id: str
    executor_instance_id: str
    executor_report: dict
    reconcile: dict
    run_id: str


def node_name(step: str) -> str:
    return step.replace(":", "_")


@dataclass(frozen=True)
class Recovery:
    status: str
    output: dict | None = None


class DurableRunner(Protocol):
    def new_run_id(self, thread_id: str) -> str: ...

    async def run(self, values: dict, thread_id: str, turn: dict, run_id: str) -> dict: ...

    async def recover(self, run_id: str) -> Recovery: ...

    def shutdown(self) -> None: ...


@dataclass(frozen=True)
class Outcome:
    """What the turn sends back: a reply, or a question that pauses the task."""

    reply: str
    question: dict | None = None


# Builds a fresh (llm or None, kv) for a durable node, inside that node's own event loop.
ClientFactory = Callable[[], tuple[Any, Kv]]


class PayRunAgent:
    ROLE = steps.COORDINATOR

    def __init__(self, *, clients: ClientFactory | None = None,
                 durable: Callable[[Any], DurableRunner] | None = None):
        builder = self._build(self._turn_deps)
        self._graph = builder.compile()
        self._clients = clients
        self._durable = durable(builder.compile()) if durable is not None else None

    @staticmethod
    def _build(turn_deps: Callable[[RunnableConfig], Any]) -> StateGraph:
        return build_graph(turn_deps)

    @property
    def is_durable(self) -> bool:
        return self._durable is not None

    def close(self) -> None:
        if self._durable is not None:
            self._durable.shutdown()

    async def answer(self, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        row = await deps.kv.get(_job_key(context_id))
        record = row[0] if row else {}
        if record.get("pending"):
            return await self._deliver_pending(context_id, deps)
        if record.get("phase") == AWAITING_APPROVAL:
            return await self._after_question(record["state"], user_words(text), context_id, deps)
        job_id = uuid.uuid4().hex
        await ledger.open_job(deps.kv, job_id)
        return await self._run(context_id, {"phase": START_PHASE, "job_id": job_id}, deps)

    async def _after_question(self, saved: dict, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        answer = text.strip().lower()
        if answer.startswith(prompts.CANCEL):
            await deps.kv.put(_job_key(context_id), {"phase": DONE, "job_id": saved["job_id"]})
            return Outcome(f"{prompts.CANCELLED}\n\n{ledger.render(await ledger.read(deps.kv, saved['job_id']))}")
        if not answer.startswith(prompts.APPROVE):
            text_, metadata = question(saved)
            return Outcome(f"{prompts.NOT_A_CHOICE}\n\n{text_}", metadata)
        return await self._run(context_id, {**saved, "phase": APPROVED_PHASE}, deps)

    async def _run(self, context_id: str, values: dict, deps: steps.Deps) -> Outcome:
        """Record the run as pending, run it, and deliver it. A pod that dies in between leaves
        the pending record for the next message to collect."""
        run_id = (self._durable.new_run_id(context_id) if self._durable is not None
                  else f"local-{uuid.uuid4().hex[:8]}")
        pending = {"phase": values["phase"], "job_id": values["job_id"], "pending": {"run_id": run_id}}
        await deps.kv.put(_job_key(context_id), pending)
        values = {**values, "run_id": run_id}
        if values["phase"] == APPROVED_PHASE:  # the handoff key: this run's Diagrid instance id
            values = {**values, "batch_id": run_id, "coordinator_instance_id": run_id}
        run_deps = replace(deps, run_id=run_id, start_boot=ledger.BOOT, durable=self._durable is not None,
                           role=self.ROLE)
        log.info("job %s: starting %s run %s", values["job_id"], values["phase"], run_id)
        if self._durable is None:
            final = await self._graph.ainvoke(values, {"configurable": {DEPS_KEY: run_deps}})
        else:
            final = await self._durable.run(values, context_id, _portable(run_deps), run_id)
        return await self._finish(context_id, final, deps.kv)

    async def _deliver_pending(self, context_id: str, deps: steps.Deps) -> Outcome:
        return await self.collect(context_id, deps.kv) or Outcome(prompts.STILL_FINISHING)

    async def collect(self, context_id: str, kv: Kv) -> Outcome | None:
        """Collect a run that started and never delivered: what Catalyst finished on the new pod.

        None when there is nothing to collect (no pending run) or the run is still going, so the
        caller keeps the task working. Moves the job record on, so each run is delivered once."""
        row = await kv.get(_job_key(context_id))
        record = row[0] if row else {}
        if not record.get("pending"):
            return None
        run_id = record["pending"]["run_id"]
        recovery = await self._durable.recover(run_id) if self._durable is not None else Recovery(GONE)
        if recovery.status == RUNNING:
            return None
        if recovery.status != COMPLETED or not recovery.output:
            await kv.put(_job_key(context_id), {"phase": DONE, "job_id": record.get("job_id", "")})
            return Outcome(prompts.LOST_RUN)
        log.info("delivering run %s, finished after a restart", run_id)
        outcome = await self._finish(context_id, recovery.output, kv)
        note = prompts.recovered_note(ledger.resumed_split(await ledger.read(kv, record["job_id"]), run_id))
        return replace(outcome, reply=note + outcome.reply)

    async def _finish(self, context_id: str, final: Mapping[str, Any], kv: Kv) -> Outcome:
        """Turn a run's final state into the reply, and record where the job now stands."""
        job_id = final["job_id"]
        key = _job_key(context_id)
        if final.get("phase") == START_PHASE:
            keep = {k: final[k] for k in ("job_id", "invoices", "holds", "to_pay", "summary", "summary_source")}
            await kv.put(key, {"phase": AWAITING_APPROVAL, "job_id": job_id, "state": keep})
            text, metadata = question(keep)
            return Outcome(text, metadata)
        await kv.put(key, {"phase": DONE, "job_id": job_id})
        return Outcome(final_reply(final, await ledger.read(kv, job_id)))

    @asynccontextmanager
    async def _turn_deps(self, config: RunnableConfig) -> AsyncIterator[steps.Deps]:
        conf = config.get("configurable") or {}
        if conf.get(DEPS_KEY) is not None:
            yield conf[DEPS_KEY]
            return
        if PORTABLE_KEY not in conf or self._clients is None:
            raise RuntimeError("node ran without turn dependencies (no in-process deps, no durable turn)")
        turn = conf[PORTABLE_KEY]
        llm, kv = self._clients()
        try:
            yield steps.Deps(llm=llm, model=turn["model"], kv=kv, traceparent=turn.get("traceparent"),
                             today=turn["today"], run_id=turn["run_id"], start_boot=turn["start_boot"],
                             durable=True, role=self.ROLE)
        finally:
            if llm is not None:
                await llm.close()
            await kv.aclose()


def build_graph(turn_deps: Callable[[RunnableConfig], Any]) -> StateGraph:
    graph = StateGraph(PayState)
    graph.add_node("route", _route_node)
    bodies = {"select": steps.select, "check": steps.check, "propose": steps.propose,
              "handoff": steps.handoff, "reconcile": steps.reconcile}
    for step in (*PART_ONE, *PART_TWO):
        graph.add_node(step, _step_node(step, bodies[step], turn_deps))
    graph.add_edge(START, "route")
    graph.add_conditional_edges("route", _branch, [PART_ONE[0], node_name(PART_TWO[0])])
    for part in (PART_ONE, PART_TWO):
        for current, following in pairwise(part):
            graph.add_edge(node_name(current), node_name(following))
        graph.add_edge(node_name(part[-1]), END)
    return graph


async def _route_node(state: PayState) -> dict:
    return {}


def _branch(state: PayState) -> str:
    return node_name(PART_TWO[0]) if state.get("phase") == APPROVED_PHASE else PART_ONE[0]


def _step_node(step: str, body: steps.Body, turn_deps: Callable[[RunnableConfig], Any]):
    async def node(state: dict, config: RunnableConfig) -> dict:  # dict: the graph's own schema
        async with turn_deps(config) as deps:
            return await steps.run_step(step, dict(state), deps, body)
    node.__name__ = step
    return node


def _invoice_node(step: str, invoice: str, body: steps.Body, applies: Callable[[dict, str], bool],
                  turn_deps: Callable[[RunnableConfig], Any]):
    async def node(state: dict, config: RunnableConfig) -> dict:  # dict: the graph's own schema
        if not applies(dict(state), invoice):
            return {}  # held (or not paid): nothing to do, nothing recorded
        async with turn_deps(config) as deps:
            return await steps.run_step(step, dict(state), deps, body, invoice)
    node.__name__ = node_name(step)
    return node


def _portable(deps: steps.Deps) -> dict:
    return {"model": deps.model, "traceparent": deps.traceparent, "today": deps.today,
            "run_id": deps.run_id, "start_boot": deps.start_boot}


def _job_key(context_id: str) -> str:
    return f"job/{context_id}"


# --- the human's approval --------------------------------------------------------------------------

def question(saved: Mapping[str, Any]) -> tuple[str, dict]:
    """(chat text, input-required metadata) for "approve paying N invoices ($X)?"."""
    total = sum(i["amount"] for i in saved["invoices"] if i["id"] in saved["to_pay"])
    header = prompts.question_header(len(saved["to_pay"]), total)
    facts = prompts.run_facts(saved["invoices"], saved["to_pay"], saved["holds"])
    parts = [saved["summary"]] if saved.get("summary") else []
    parts += [facts, f"_Summary: {saved.get('summary_source', 'template')}_", "", f"**{header}** Reply approve / cancel."]
    options = [(prompts.APPROVE, f"Pay {len(saved['to_pay'])} invoices, {bank.money(total)}"),
               (prompts.CANCEL, "Pay nothing")]
    return "\n\n".join(parts), question_metadata(header, options)


def user_words(text: str) -> str:
    """The user's own message: the platform may wrap it with a date line and a history preamble."""
    if _CURRENT_MESSAGE in text:
        text = text.rsplit(_CURRENT_MESSAGE, 1)[1]
    return _PLATFORM_LINE.sub("", text).strip()


# --- the final reply -------------------------------------------------------------------------------

def final_reply(final: Mapping[str, Any], book: dict) -> str:
    report = final.get("reconcile") or {}
    line = prompts.counts_line(report, final.get("holds") or {}) if report else "Reconcile did not run."
    status = "Reconciled: every approved invoice paid exactly once." if report.get("correct") else \
        "**Reconcile found a problem** (see above)."
    per_invoice = report.get("payments_per_invoice") or {}
    counts = ", ".join(f"{iid}×{n}" for iid, n in per_invoice.items())
    executor = final.get("executor_report") or {}
    return "\n".join([
        f"**{line}**", "",
        f"Paid {bank.money(report.get('paid_cents', 0))} of {bank.money(report.get('expected_cents', 0))} "
        f"expected. {status}",
        f"Batch `{final.get('batch_id', '')}` accepted by the executor {report.get('batch_accepted_count', 0)} "
        f"time(s); {report.get('batch_repeat_sends', 0)} repeat send(s) answered from its state store. "
        f"Dedup hits at the bank/outbox: {report.get('dedup_hits', 0)}.",
        f"Payments per invoice: {counts}",
        "Handoff metrics: " + ", ".join(f"{k} {v}" for k, v in (report.get("metrics") or {}).items()),
        f"Coordinator run `{final.get('run_id', '')}` · executor run `{final.get('executor_instance_id', '')}` · "
        f"exactly-once {'on' if executor.get('exactly_once', True) else 'OFF'}",
        "", "**Coordinator**", "", ledger.render(book),
        "", "**Executor**", "", ledger.render({"entries": executor.get("ledger") or []})])
