"""The PayRun steps, for two agents.

coordinator
    run 1   select     approved, due invoices from the Relate graph
            check      three graph checks; flagged invoices are held, not paid
            propose    a short summary (LLM if one is configured, else a fixed template)
    run 2   handoff    A2A SendMessage of the batch to the executor, handoff key batch_id = this
                       run's Diagrid instance id; then waits (re-sending the same key) for its report
            reconcile  paid vs approved, from the bank statement in the executor's report: exactly
                       once, none skipped, held ones untouched
executor (one run per batch)
            pay:<id>   one durable activity per invoice: the sandbox bank, idempotency key
                       = batch_id + invoice id
            remit:<id> the remittance email to the vendor's outbox, same key
            report     reads every invoice's account back from the bank into the batch record

`run_step` wraps every step: it counts the attempt in the state store, opens a span with the
Diagrid instance id, step, invoice, attempt, pod, resumed_from_saved_state and dedup_hit, honours
CRASH_AT before the step and right after its effect, and appends the step to the ledger.

Activities are at least once: a pod that dies after the bank accepted a payment but before the
activity returned runs `pay` again on the new pod. The bank finds the idempotency key and returns
the original confirmation (dedup_hit) instead of paying twice. Likewise a coordinator that dies after
sending the batch re-sends the same batch_id, and the executor does not start a second batch.

A bank error raises, so Dapr retries the activity (its policy allows 3 attempts). The third error
does not raise: the invoice is marked failed and reconcile reports it, so one bad payment does not
fail the whole run. In process (no Catalyst) run_step retries itself the same way.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

import bank
import graphdb
import handoff as a2a_handoff
import ledger
import prompts
from crash import maybe_crash
from nasiko_trace import bound_traceparent
from store import Kv, incr, update

log = logging.getLogger("payrun.steps")

MAX_ATTEMPTS = 3          # Dapr's activity retry policy in diagrid.agent.langgraph
RETRY_SECONDS = 1.0       # in-process retries only
LLM_TIMEOUT_SECONDS = 30.0
POLL_SECONDS = 2.0        # coordinator: how often it re-sends the batch while waiting for the report
HANDOFF_WAIT_SECONDS = 600.0
COORDINATOR, EXECUTOR = "coordinator", "executor"


@dataclass(frozen=True)
class Deps:
    llm: Any                 # AsyncOpenAI, or None when no LLM is configured
    model: str
    kv: Kv
    traceparent: str | None
    today: str
    run_id: str = ""         # the Diagrid workflow instance id (in process: a local run id)
    start_boot: str = ""     # the process that started this run
    durable: bool = False
    role: str = COORDINATOR


# A step body returns (state update, ledger info). Info: result text, invoice, dedup_hit.
Body = Callable[[dict, Deps], Awaitable[tuple[dict, dict]]]


@contextmanager
def _span(step: str, state: dict, deps: Deps, invoice: str | None, attempt: int, resumed: bool):
    parent = (TraceContextTextMapPropagator().extract({"traceparent": deps.traceparent})
              if deps.traceparent else None)
    with trace.get_tracer("payrun").start_as_current_span(f"payrun.{deps.role}.{step}", context=parent) as span:
        span.set_attribute("agent", deps.role)
        span.set_attribute("diagrid.instance_id", deps.run_id)
        if state.get("batch_id"):
            span.set_attribute("batch_id", state["batch_id"])
        coordinator = state.get("coordinator_instance_id") or (deps.run_id if deps.role == COORDINATOR else "")
        executor = state.get("executor_instance_id") or (deps.run_id if deps.role == EXECUTOR else "")
        if coordinator:
            span.set_attribute("coordinator.instance_id", coordinator)
        if executor:
            span.set_attribute("executor.instance_id", executor)
        span.set_attribute("step", step)
        if invoice:
            span.set_attribute("invoice", invoice)
        span.set_attribute("attempt", attempt)
        span.set_attribute("pod", ledger.host())
        span.set_attribute("process.boot", ledger.BOOT)
        span.set_attribute("resumed_from_saved_state", resumed)
        span.set_attribute("exactly_once", bank.exactly_once())
        yield span


async def run_step(step: str, state: dict, deps: Deps, body: Body, invoice: str | None = None) -> dict:
    while True:
        try:
            return await _run_once(step, state, deps, body, invoice)
        except bank.BankError:
            if deps.durable:
                raise  # Dapr retries the activity
            await asyncio.sleep(RETRY_SECONDS)


async def _run_once(step: str, state: dict, deps: Deps, body: Body, invoice: str | None) -> dict:
    job_id = state["job_id"]
    attempt = await incr(deps.kv, f"attempt/{deps.run_id}/{step}")
    resumed = bool(deps.start_boot) and deps.start_boot != ledger.BOOT
    with _span(step, state, deps, invoice, attempt, resumed) as span:
        await maybe_crash(deps.kv, job_id, step, "before")
        try:
            update, info = await body(state, deps)
        except bank.BankError as e:
            span.record_exception(e)
            errors = await incr(deps.kv, f"errors/{deps.run_id}/{step}")
            log.warning("step %s of run %s: bank error %d/%d: %s", step, deps.run_id, errors, MAX_ATTEMPTS, e)
            if errors < MAX_ATTEMPTS:
                raise
            update = {"failed": {**(state.get("failed") or {}), invoice: str(e)}}
            info = {"result": f"FAILED after {errors} attempts: {e}"}
            span.set_attribute("payment_failed", True)
        await maybe_crash(deps.kv, job_id, step, "after_effect")
        dedup = bool(info.get("dedup_hit"))
        span.set_attribute("dedup_hit", dedup)
        await ledger.record(deps.kv, job_id, {"step": step, "agent": deps.role, "run_id": deps.run_id,
                                              "attempt": attempt,
                                              "resumed": resumed, "dedup_hit": dedup,
                                              "result": info.get("result", "")})
    log.info("step %s of run %s done (attempt %d, dedup %s)", step, deps.run_id, attempt, dedup)
    return update


# --- run 1 -----------------------------------------------------------------------------------------

async def select(state: dict, deps: Deps) -> tuple[dict, dict]:
    invoices = await asyncio.to_thread(graphdb.approved_invoices)
    total = sum(i["amount"] for i in invoices)
    return {"invoices": invoices}, {"result": f"{len(invoices)} approved, due ({bank.money(total)})"}


async def check(state: dict, deps: Deps) -> tuple[dict, dict]:
    holds = await asyncio.to_thread(graphdb.checks)
    candidates = [i["id"] for i in state["invoices"] if i["id"] not in holds]
    # The bank lives in the executor's state store: ask it which of these any batch already paid.
    for iid, other in (await a2a_handoff.lookup_paid(candidates)).items():
        holds = {**holds, iid: [*holds.get(iid, []), f"already paid in {other['batch_id']}, {other['confirmation']}"]}
    to_pay = [i["id"] for i in state["invoices"] if i["id"] not in holds]
    return {"holds": holds, "to_pay": to_pay}, {"result": f"{len(to_pay)} to pay, {len(holds)} held"}


async def propose(state: dict, deps: Deps) -> tuple[dict, dict]:
    facts = prompts.run_facts(state["invoices"], state["to_pay"], state["holds"])
    summary, source = None, "template (no LLM configured)"
    if deps.llm is not None:
        try:
            summary = await _llm_summary(deps, facts)
            source = "LLM"
        except Exception as e:  # the template below is the fallback; the reply says which was used
            log.warning("propose: LLM summary failed, using the template: %s", type(e).__name__)
            source = f"template (LLM failed: {type(e).__name__})"
    return {"summary": summary or "", "summary_source": source}, {"result": f"summary: {source}"}


async def _llm_summary(deps: Deps, facts: str) -> str:
    with bound_traceparent(deps.traceparent or ""):
        response = await asyncio.wait_for(deps.llm.chat.completions.create(
            model=deps.model, max_tokens=300,
            messages=[{"role": "system", "content": prompts.PROPOSE_SYSTEM}, {"role": "user", "content": facts}],
            extra_headers={"traceparent": deps.traceparent} if deps.traceparent else None),
            LLM_TIMEOUT_SECONDS)
    text = (response.choices[0].message.content or "").strip()
    if not text:
        raise ValueError("empty summary")
    return text


# --- coordinator run 2 ----------------------------------------------------------------------------

def batch_payload(state: dict) -> dict:
    return {"type": a2a_handoff.BATCH_TYPE, "batch_id": state["batch_id"],
            "coordinator_instance_id": state["coordinator_instance_id"],
            "invoices": [i for i in state["invoices"] if i["id"] in state["to_pay"]]}


def handoff_attempts_key(batch_id: str) -> str:
    return f"handoff_attempts/{batch_id}"


def handoff_failures_key(batch_id: str) -> str:
    return f"handoff_failures/{batch_id}"


async def _send(kv: Kv, payload: dict, deadline: float) -> dict:
    """Send (or re-send) the batch; while the executor is unreachable (e.g. its pod is restarting)
    keep trying until the deadline. Safe because every send carries the same batch_id. Without this
    the activity's three Dapr attempts (1 s, 2 s apart) run out before a restarted executor is up."""
    loop = asyncio.get_running_loop()
    while True:
        await incr(kv, handoff_attempts_key(payload["batch_id"]))   # metric: every send attempt
        try:
            return await a2a_handoff.send(payload)
        except a2a_handoff.HandoffError as e:
            await incr(kv, handoff_failures_key(payload["batch_id"]))
            if loop.time() > deadline:
                raise
            log.warning("handoff %s: %s; trying again in %.0f s", payload["batch_id"], e, POLL_SECONDS)
            await asyncio.sleep(POLL_SECONDS)


async def handoff(state: dict, deps: Deps) -> tuple[dict, dict]:
    """Send the batch, record the send, then wait for the executor's report by re-sending the same
    batch_id. A re-run (pod died after sending) sends the same batch_id again: the executor answers
    with the batch it already accepted instead of starting another."""
    payload = batch_payload(state)
    batch_id = payload["batch_id"]
    span = trace.get_current_span()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + HANDOFF_WAIT_SECONDS
    status = await _send(deps.kv, payload, deadline)
    await maybe_crash(deps.kv, state["job_id"], "handoff", "after_send")
    executor_id = status.get("executor_instance_id", "")
    span.set_attribute("executor.instance_id", executor_id)
    await update(deps.kv, f"handoff/{batch_id}", lambda r: {**(r or {}), "sent": True,
                                                           "executor_instance_id": executor_id,
                                                           "first_reply": (r or {}).get("first_reply") or status.get("status")})
    while status.get("status") != "done":
        if loop.time() > deadline:
            raise a2a_handoff.HandoffError(f"batch {batch_id} not done after {HANDOFF_WAIT_SECONDS:.0f} s: {status}")
        await asyncio.sleep(POLL_SECONDS)
        status = await _send(deps.kv, payload, deadline)
    repeat = status.get("accepted_count", 0) > 1
    span.set_attribute("executor.accepted_count", status.get("accepted_count", 0))
    span.set_attribute("handoff.send_attempts", await _count(deps.kv, handoff_attempts_key(batch_id)))
    result = (f"batch {batch_id} → executor {executor_id}: accepted {status.get('accepted_count')}x, "
              f"{status.get('repeat_count')} repeat send(s) answered from the state store")
    return ({"executor_instance_id": executor_id, "executor_report": status},
            {"result": result + (" · ACCEPTED MORE THAN ONCE" if repeat else "")})


async def _count(kv: Kv, key: str) -> int:
    row = await kv.get(key)
    return row[0] if row else 0


async def handoff_metrics(kv: Kv, run_id: str, batch_id: str, executor_report: dict) -> dict:
    """Eval metrics of the handoff, from the coordinator's state store and the executor's report:

    handoff_send_attempts     every A2A send of the batch: first send, polls, re-sends after a
                              restart, and attempts that failed
    handoff_send_failures     attempts that got no batch status back (executor unreachable or erroring)
    handoff_activity_runs     times the handoff activity started (> 1: re-run after a crash or a retry)
    executor_accept_repeats   sends the executor answered from an already-accepted batch (polls and
                              re-sends); the batch was not started again for any of them
    batch_accepted_count      times the executor accepted (started) this batch: must be 1
    dedup_hits                pay/remit calls the bank or outbox answered with the original
    """
    return {"handoff_send_attempts": await _count(kv, handoff_attempts_key(batch_id)),
            "handoff_send_failures": await _count(kv, handoff_failures_key(batch_id)),
            "handoff_activity_runs": await _count(kv, f"attempt/{run_id}/handoff"),
            "executor_accept_repeats": executor_report.get("repeat_count", 0),
            "batch_accepted_count": executor_report.get("accepted_count", 0),
            "dedup_hits": executor_report.get("dedup_hits", 0)}


async def reconcile(state: dict, deps: Deps) -> tuple[dict, dict]:
    """Approved vs the bank statement the executor read back from the bank (not workflow state)."""
    holds = state.get("holds") or {}
    executor_report = state.get("executor_report") or {}
    statement = (executor_report.get("result") or {}).get("statement") or {}
    failed = (executor_report.get("result") or {}).get("failed") or {}
    already_paid = (executor_report.get("result") or {}).get("already_paid") or {}
    report = {"paid_once": [], "duplicated": [], "skipped": [], "failed": [], "held_untouched": [],
              "held_but_paid": [], "remit_missing": [], "remit_duplicated": [], "held_already_paid": [],
              "duplicated_cents": 0, "paid_cents": 0, "expected_cents": 0,
              "batch_accepted_count": executor_report.get("accepted_count", 0),
              "batch_repeat_sends": executor_report.get("repeat_count", 0),
              "payments_per_invoice": {}, "dedup_hits": executor_report.get("dedup_hits", 0)}
    for invoice in state["invoices"]:
        iid = invoice["id"]
        entry = statement.get(iid) or {"transfers": [], "emails": 0}
        sent = entry["transfers"]
        report["payments_per_invoice"][iid] = len(sent)
        report["paid_cents"] += sum(t["amount"] for t in sent)
        if iid in holds:
            report["held_untouched" if not sent else "held_but_paid"].append(iid)
            continue
        if iid in already_paid and not sent:
            report["held_already_paid"].append(iid)  # another batch paid it; the executor sent nothing
            continue
        if iid in failed:
            report["failed"].append(iid)
        else:
            report["expected_cents"] += invoice["amount"]
            if len(sent) == 1:
                report["paid_once"].append(iid)
            elif not sent:
                report["skipped"].append(iid)
        if len(sent) > 1:
            report["duplicated"].append(iid)
            report["duplicated_cents"] += invoice["amount"] * (len(sent) - 1)
        if sent and not entry["emails"]:
            report["remit_missing"].append(iid)
        elif entry["emails"] > 1:
            report["remit_duplicated"].append(iid)
    report["correct"] = (not report["duplicated"] and not report["skipped"] and not report["held_but_paid"]
                         and report["paid_cents"] == report["expected_cents"]
                         and not report["remit_missing"] and not report["remit_duplicated"]
                         and report["batch_accepted_count"] == 1)
    report["metrics"] = await handoff_metrics(deps.kv, deps.run_id, state["batch_id"], executor_report)
    # held because another batch paid them: by the coordinator's check, or skipped by the executor
    report["metrics"]["held_already_paid"] = len(report["held_already_paid"]) + sum(
        1 for reasons in holds.values() if any(r.startswith("already paid in ") for r in reasons))
    span = trace.get_current_span()
    for name, value in report["metrics"].items():
        span.set_attribute(f"payrun.{name}", value)
    span.set_attribute("payrun.reconciled", report["correct"])
    return {"reconcile": report}, {"result": prompts.counts_line(report, holds)}


# --- executor (one run per batch) ------------------------------------------------------------------

def _invoice(state: dict, invoice_id: str) -> dict:
    return next(i for i in state["invoices"] if i["id"] == invoice_id)


def pay(invoice_id: str) -> Body:
    async def body(state: dict, deps: Deps) -> tuple[dict, dict]:
        result = await bank.pay(deps.kv, state["batch_id"], _invoice(state, invoice_id))
        if "already_paid" in result:
            other = result["already_paid"]
            already = {**(state.get("already_paid") or {}), invoice_id: other}
            return {"already_paid": already}, {"result": f"skipped: already paid in {other['batch_id']}, "
                                                         f"{other['confirmation']}"}
        payments = {**(state.get("payments") or {}), invoice_id: result}
        verb = "already paid, original confirmation" if result["dedup_hit"] else "paid"
        return {"payments": payments}, {"result": f"{verb} {result['confirmation']} "
                                                  f"{bank.money(result['amount'])}",
                                        "dedup_hit": result["dedup_hit"]}
    return body


def remit(invoice_id: str) -> Body:
    async def body(state: dict, deps: Deps) -> tuple[dict, dict]:
        if invoice_id not in (state.get("payments") or {}):
            return {}, {"result": "no remittance: not paid by this batch"}
        confirmation = state["payments"][invoice_id]["confirmation"]
        result = await bank.remit(deps.kv, state["batch_id"], _invoice(state, invoice_id), confirmation)
        remits = {**(state.get("remits") or {}), invoice_id: result["message_id"]}
        verb = "already queued" if result["dedup_hit"] else "queued"
        return {"remits": remits}, {"result": f"{verb} {result['message_id']}", "dedup_hit": result["dedup_hit"]}
    return body


def batch_key(batch_id: str) -> str:
    return f"batch/{batch_id}"


async def report(state: dict, deps: Deps) -> tuple[dict, dict]:
    """Read every invoice's account and outbox back from the bank; mark the batch done."""
    batch_id = state["batch_id"]
    statement = {}
    for invoice in state["invoices"]:
        sent = await bank.transfers(deps.kv, batch_id, invoice["id"])
        mails = await bank.emails(deps.kv, batch_id, invoice["id"])
        statement[invoice["id"]] = {"transfers": [{k: t[k] for k in ("confirmation", "amount", "at", "boot")}
                                                  for t in sent], "emails": len(mails)}
    result = {"statement": statement, "failed": state.get("failed") or {},
              "already_paid": state.get("already_paid") or {}}
    await update(deps.kv, batch_key(batch_id), lambda r: {**r, "status": "done", "result": result})
    paid = sum(1 for s in statement.values() if s["transfers"])
    return {"report": result}, {"result": f"bank statement: {paid} of {len(statement)} invoices paid"}
