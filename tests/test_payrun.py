"""PayRun: the three graph checks, the idempotent sandbox bank, the coordinator → executor handoff,
and full in-process runs of both agents (the handoff calls the executor agent directly)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import asyncio

import bank
import card
import graphdb
import handoff
import steps
from batch import BatchAgent
from graph import COMPLETED, PayRunAgent, Recovery
from store import MEMORY

TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
CTX = "ctx-1"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    MEMORY.clear()
    monkeypatch.setenv("BANK_DELAY_SECONDS", "0")
    monkeypatch.delenv("EXACTLY_ONCE", raising=False)
    monkeypatch.delenv("BANK_FAIL", raising=False)
    monkeypatch.delenv("CRASH_AT", raising=False)
    monkeypatch.setattr(steps, "RETRY_SECONDS", 0)
    monkeypatch.setattr(steps, "POLL_SECONDS", 0.01)
    executor = BatchAgent()

    async def send(payload, **_):
        exec_deps = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x")
        return json.loads((await executor.answer(json.dumps(payload), payload["batch_id"], exec_deps)).reply)

    monkeypatch.setattr(handoff, "send", send)
    yield executor
    MEMORY.clear()


def deps(llm=None) -> steps.Deps:
    return steps.Deps(llm=llm, model="m", kv=MEMORY, traceparent=TP, today="2026-12-11")


INVOICE = {"id": "INV-007", "vendor": "Granite Legal LLP", "account": "SBX-ACCT-1007", "amount": 540000,
           "number": "GL-2025-131"}


# --- the checks ------------------------------------------------------------------------------------

def test_the_three_checks_hold_exactly_the_planted_invoices():
    holds = graphdb.checks()
    assert sorted(holds) == ["INV-005", "INV-011", "INV-016"]
    assert "duplicate of already-paid invoice INV-008" in holds["INV-005"][0]
    assert "already in open batch BATCH-1201" in holds["INV-011"][0]
    assert "shares bank account SBX-ACCT-1004" in holds["INV-016"][0]


def test_select_reads_twenty_approved_invoices_from_the_graph():
    invoices = graphdb.approved_invoices()
    assert [i["id"] for i in invoices] == [f"INV-{n:03d}" for n in range(1, 21)]


# --- the bank --------------------------------------------------------------------------------------

async def test_a_repeated_payment_with_the_same_key_returns_the_original_confirmation():
    first = await bank.pay(MEMORY, "run-1", INVOICE)
    again = await bank.pay(MEMORY, "run-1", INVOICE)
    assert not first["dedup_hit"] and again["dedup_hit"]
    assert again["confirmation"] == first["confirmation"]
    assert len(await bank.transfers(MEMORY, "run-1", "INV-007")) == 1


async def test_without_exactly_once_a_repeat_pays_twice():
    env = {"EXACTLY_ONCE": "off", "BANK_DELAY_SECONDS": "0"}
    await bank.pay(MEMORY, "run-1", INVOICE, env=env)
    again = await bank.pay(MEMORY, "run-1", INVOICE, env=env)
    assert not again["dedup_hit"]
    assert len(await bank.transfers(MEMORY, "run-1", "INV-007")) == 2


async def test_another_run_is_another_key():
    await bank.pay(MEMORY, "run-1", INVOICE)
    other = await bank.pay(MEMORY, "run-2", INVOICE)
    assert not other["dedup_hit"]


async def test_a_pay_step_that_runs_again_after_its_effect_is_a_dedup_hit_in_the_ledger():
    """The activity re-run after a crash in the after_effect window: same run id, same invoice."""
    state = {"job_id": "job-1", "batch_id": "run-1", "invoices": [INVOICE], "to_pay": ["INV-007"]}
    d = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x", run_id="run-1", start_boot="old")
    first = await steps.run_step("pay:INV-007", state, d, steps.pay("INV-007"), "INV-007")
    again = await steps.run_step("pay:INV-007", state, d, steps.pay("INV-007"), "INV-007")
    assert again["payments"]["INV-007"]["confirmation"] == first["payments"]["INV-007"]["confirmation"]
    entries = (await MEMORY.get("ledger/job-1"))[0]["entries"]
    assert [(e["attempt"], e["dedup_hit"], e["resumed"]) for e in entries] == [(1, False, True), (2, True, True)]
    assert len(await bank.transfers(MEMORY, "run-1", "INV-007")) == 1


# --- full runs -------------------------------------------------------------------------------------

async def run_job(agent: PayRunAgent, *answers: str) -> list[str]:
    replies = [(await agent.answer("Prepare this week's payment run", CTX, deps())).reply]
    for answer in answers:
        replies.append((await agent.answer(answer, CTX, deps())).reply)
    return replies


async def test_full_run_without_an_llm_uses_the_template_and_pays_17_once():
    agent = PayRunAgent()
    first = await agent.answer("Prepare this week's payment run", CTX, deps())
    assert "Approve paying 17 invoices" in first.reply
    assert "template (no LLM configured)" in first.reply
    assert [o["label"] for o in first.question["options"]] == ["approve", "cancel"]
    done = (await agent.answer("approve", CTX, deps())).reply
    assert "17 paid once, 0 skipped, 3 held" in done
    assert "Reconciled: every approved invoice paid exactly once." in done
    assert "accepted by the executor 1 time(s)" in done
    assert "Handoff metrics: handoff_send_attempts " in done and "handoff_send_failures 0" in done
    assert "handoff_activity_runs 1" in done and "batch_accepted_count 1" in done
    assert "| pay:INV-007 |" in done and "| pay:INV-005 |" not in done
    assert "| handoff |" in done


async def test_an_llm_failure_falls_back_to_the_template():
    class Broken:
        class chat:
            class completions:
                @staticmethod
                async def create(**kwargs):
                    raise ConnectionError("router down")

    agent = PayRunAgent()
    first = await agent.answer("Prepare this week's payment run", CTX, deps(llm=Broken()))
    assert "template (LLM failed: ConnectionError)" in first.reply
    assert "Approve paying 17 invoices" in first.reply


async def test_cancel_pays_nothing():
    replies = await run_job(PayRunAgent(), "cancel")
    assert "No invoice was paid" in replies[-1]


async def test_an_unclear_answer_asks_again():
    replies = await run_job(PayRunAgent(), "maybe", "approve")
    assert "Reply **approve**" in replies[1]
    assert "17 paid once" in replies[2]


async def test_bank_errors_are_retried_and_the_third_marks_the_invoice_failed(monkeypatch):
    monkeypatch.setenv("BANK_FAIL", "INV-002:2")
    assert "17 paid once, 0 skipped" in (await run_job(PayRunAgent(), "approve"))[-1]
    MEMORY.clear()
    monkeypatch.setenv("BANK_FAIL", "INV-002:3")
    done = (await run_job(PayRunAgent(), "approve"))[-1]
    assert "16 paid once, 0 skipped, 3 held" in done and "FAILED: INV-002" in done


class LostReplyRunner:
    """A durable runner whose first run 2 'dies with the pod'; Catalyst finishes it elsewhere."""

    def __init__(self, graph):
        self.graph = graph
        self.finished: dict = {}

    def new_run_id(self, thread_id: str) -> str:
        return f"payrun-{thread_id}-{len(self.finished)}"

    async def run(self, values, thread_id, turn, run_id):
        from graph import PORTABLE_KEY
        final = await self.graph.ainvoke(values, {"configurable": {PORTABLE_KEY: turn}})
        self.finished[run_id] = final
        if values["phase"] == "approved":
            raise ConnectionError("pod died before the reply was sent")
        return final

    async def recover(self, run_id):
        return Recovery(COMPLETED, self.finished[run_id])

    def shutdown(self):
        pass


async def test_a_run_finished_after_a_restart_is_delivered_by_the_next_message_without_new_work():
    agent = PayRunAgent(clients=lambda: (None, MEMORY), durable=LostReplyRunner)
    await agent.answer("Prepare this week's payment run", CTX, deps())
    with pytest.raises(ConnectionError):
        await agent.answer("approve", CTX, deps())
    delivered = (await agent.answer("anything", CTX, deps())).reply
    assert "17 paid once, 0 skipped, 3 held" in delivered
    assert "Recovered after a restart" in delivered


def test_card_json_matches_the_served_card():
    root = Path(__file__).resolve().parent.parent
    for role, path in card.CARD_FILES.items():
        doc = json.loads((root / path).read_text())
        r = card.ROLES[role]
        assert (doc["name"], doc["description"], doc["version"]) == (r["name"], r["description"], card.AGENT_VERSION)
        skill = doc["skills"][0]
        assert (skill["id"], skill["name"], skill["description"]) == (r["skill_id"], r["skill_name"],
                                                                       r["skill_description"])
        assert doc["capabilities"]["streaming"] is True


# --- the handoff -----------------------------------------------------------------------------------

def batch(batch_id="payrun-ctx-abc"):
    invoices = [i for i in graphdb.approved_invoices() if i["id"] not in ("INV-005", "INV-011", "INV-016")]
    return {"type": handoff.BATCH_TYPE, "batch_id": batch_id, "coordinator_instance_id": batch_id,
            "invoices": invoices}


async def wait_done(batch_id):
    for _ in range(500):
        status = await handoff.send(batch(batch_id))
        if status["status"] == "done":
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("batch did not finish")


async def test_the_executor_accepts_a_batch_once_and_answers_repeats_from_the_state_store():
    first = await handoff.send(batch())
    again = await handoff.send(batch())
    assert first["accepted_count"] == 1 and again["accepted_count"] == 1 and again["repeat_count"] == 1
    done = await wait_done("payrun-ctx-abc")
    assert done["accepted_count"] == 1
    statement = done["result"]["statement"]
    assert len(statement) == 17 and all(len(s["transfers"]) == 1 and s["emails"] == 1 for s in statement.values())


async def test_a_coordinator_that_resends_after_a_restart_does_not_start_a_second_batch():
    """handoff:after_send: the re-run handoff activity sends the same batch_id again."""
    state = {"job_id": "job-c", "batch_id": "payrun-ctx-r", "coordinator_instance_id": "payrun-ctx-r",
             "invoices": graphdb.approved_invoices(), "to_pay": [i["id"] for i in batch()["invoices"]]}
    d = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x", run_id="payrun-ctx-r")
    await handoff.send(steps.batch_payload(state))          # the send before the crash
    update, _ = await steps.handoff(state, d)               # the re-run on the new pod
    assert update["executor_report"]["accepted_count"] == 1
    assert update["executor_report"]["repeat_count"] >= 1
    statement = update["executor_report"]["result"]["statement"]
    assert {iid: len(s["transfers"]) for iid, s in statement.items()} == {iid: 1 for iid in statement}


async def test_an_executor_restarted_mid_batch_restarts_the_run_and_pays_nothing_twice(clean):
    first = clean
    await handoff.send(batch("payrun-ctx-x"))
    await asyncio.sleep(0)                      # let the batch start
    task = first._local["payrun-ctx-x"]
    task.cancel()                               # the process died mid-batch
    with pytest.raises(asyncio.CancelledError):
        await task
    first._local.clear()                        # a new process knows no running batch
    done = await wait_done("payrun-ctx-x")
    assert done["accepted_count"] == 1
    assert all(len(s["transfers"]) == 1 for s in done["result"]["statement"].values())


async def test_without_exactly_once_a_resend_starts_a_second_batch_and_pays_twice(monkeypatch):
    monkeypatch.setenv("EXACTLY_ONCE", "off")
    await handoff.send(batch("payrun-ctx-off"))
    second = await handoff.send(batch("payrun-ctx-off"))
    assert second["accepted_count"] == 2


async def test_the_handoff_waits_out_an_executor_that_is_restarting(monkeypatch):
    """Found in the first local crash run: the coordinator's re-run handoff hit an executor that was
    itself restarting, used up Dapr's three quick attempts and the coordinator workflow failed."""
    real = handoff.send
    down = {"left": 2}

    async def flaky(payload, **kw):
        if down["left"]:
            down["left"] -= 1
            raise handoff.HandoffError("executor handoff failed: ConnectError")
        return await real(payload, **kw)

    monkeypatch.setattr(handoff, "send", flaky)
    state = {"job_id": "job-f", "batch_id": "payrun-ctx-f", "coordinator_instance_id": "payrun-ctx-f",
             "invoices": graphdb.approved_invoices(), "to_pay": [i["id"] for i in batch()["invoices"]]}
    d = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x", run_id="payrun-ctx-f")
    update, _ = await steps.handoff(state, d)
    assert update["executor_report"]["status"] == "done" and update["executor_report"]["accepted_count"] == 1
    metrics = await steps.handoff_metrics(MEMORY, "payrun-ctx-f", "payrun-ctx-f", update["executor_report"])
    assert metrics["handoff_send_failures"] == 2
    # every attempt is counted; the executor saw all but the 2 failed ones, and accepted only the first
    assert metrics["handoff_send_attempts"] == 2 + 1 + metrics["executor_accept_repeats"]
    assert metrics["batch_accepted_count"] == 1


async def test_reconcile_counts_a_resend_after_a_restart_as_an_accept_repeat_not_a_new_batch():
    """handoff:after_send then the re-run: one more attempt and one more repeat, still one batch."""
    state = {"job_id": "job-m", "batch_id": "payrun-ctx-m", "coordinator_instance_id": "payrun-ctx-m",
             "invoices": graphdb.approved_invoices(), "holds": graphdb.checks(),
             "to_pay": [i["id"] for i in batch()["invoices"]]}
    d = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x", run_id="payrun-ctx-m")
    await steps.run_step("handoff", state, d, steps.handoff)       # pretend: this attempt's process died
    update = await steps.run_step("handoff", state, d, steps.handoff)  # the re-run on the new pod
    result = await steps.run_step("reconcile", {**state, **update}, d, steps.reconcile)
    report = result["reconcile"]
    m = report["metrics"]
    assert report["correct"] and len(report["paid_once"]) == 17
    assert m["handoff_activity_runs"] == 2
    assert m["batch_accepted_count"] == 1 and m["executor_accept_repeats"] >= 1
    assert m["handoff_send_attempts"] == 1 + m["executor_accept_repeats"]


def test_on_nasiko_the_executor_is_reached_through_the_platform_proxy_on_the_internal_host():
    env = {"EXECUTOR_AGENT_ID": "d1747437", "NASIKO_STATE_URL": "http://10.24.0.15:8080/api/agent-state",
           "MCP_GATEWAY_TOKEN": "ngt_x"}
    assert handoff.executor_url(env) == "http://10.24.0.15:8080/api/agents/d1747437/"
    assert handoff.auth_headers(env) == {"Authorization": "Bearer ngt_x"}
    assert handoff.executor_url({**env, "EXECUTOR_URL": "http://localhost:8001/"}) == "http://localhost:8001/"
    assert handoff.executor_url({}) == handoff.DEFAULT_URL and handoff.auth_headers({}) == {}


def test_pay_delay_seconds_sets_the_sleep_before_each_bank_payment():
    assert bank._delay({"PAY_DELAY_SECONDS": "3"}) == 3.0
    assert bank._delay({"PAY_DELAY_SECONDS": "3", "BANK_DELAY_SECONDS": "0"}) == 3.0
    assert bank._delay({"BANK_DELAY_SECONDS": "0"}) == 0.0
    assert bank._delay({}) == bank.DEFAULT_DELAY_SECONDS


# --- crack 3: a second batch must not pay an invoice another batch paid -----------------------------

async def test_another_batch_cannot_pay_an_invoice_already_paid_and_gets_the_original_payment():
    first = await bank.pay(MEMORY, "batch-A", INVOICE)
    second = await bank.pay(MEMORY, "batch-B", INVOICE)
    assert second["already_paid"] == {"batch_id": "batch-A", "confirmation": first["confirmation"]}
    assert await bank.transfers(MEMORY, "batch-B", "INV-007") == []
    again = await bank.pay(MEMORY, "batch-A", INVOICE)          # batch A's own re-run is still a dedup hit
    assert again["dedup_hit"] and again["confirmation"] == first["confirmation"]


async def test_the_executor_skips_an_invoice_another_batch_paid_and_reconcile_holds_it(clean):
    await bank.pay(MEMORY, "batch-A", INVOICE)
    state = {"job_id": "batch-B", "batch_id": "batch-B", "invoices": [INVOICE], "to_pay": ["INV-007"]}
    d = steps.Deps(llm=None, model="m", kv=MEMORY, traceparent=TP, today="x", run_id="exec-batch-B")
    await MEMORY.put(steps.batch_key("batch-B"), {"status": "running"})
    state = {**state, **await steps.run_step("pay:INV-007", state, d, steps.pay("INV-007"), "INV-007")}
    state = {**state, **await steps.run_step("remit:INV-007", state, d, steps.remit("INV-007"), "INV-007")}
    state = {**state, **await steps.run_step("report", state, d, steps.report)}
    assert state["already_paid"]["INV-007"]["batch_id"] == "batch-A"
    assert await bank.emails(MEMORY, "batch-B", "INV-007") == []
    entries = (await MEMORY.get("ledger/batch-B"))[0]["entries"]
    assert entries[0]["result"].startswith("skipped: already paid in batch-A, SBX-PAY-")


async def test_a_second_approved_run_pays_nothing_and_holds_every_invoice_with_its_payment():
    first = await run_job(PayRunAgent(), "Prepare this week's payment run", "approve")
    assert "17 paid once, 0 skipped, 3 held" in first[-1]
    second = await run_job(PayRunAgent(), "Prepare this week's payment run")
    assert "Approve paying 0 invoices" in second[-1]
    assert second[-1].count("already paid in ") == 17
