# PayRun: a payment-run agent that pays every invoice exactly once, even when you kill it

Durable Agents Hack Day (HackerSquad x Diagrid), Fri Dec 11, AWS Builder Loft SF.
**SUBMISSION DEADLINE: 4:00 PM PST (Dec 12 00:00 UTC). Hard stop on building at 3:00 PM. Live demos 5:30 PM.**

---

## 1. Judging (kickoff slide) and how PayRun scores

| Weight | Criterion | PayRun |
|---|---|---|
| 40% | Resilience: Diagrid (Dapr Workflows); interrupt live after >= 2 completed steps; resume the same run from saved state; finishes correctly | Judges kill the pod during the payment loop or while waiting for approval. New pod, same Diagrid run ID, continues at the next invoice. Every invoice paid exactly once, none skipped. |
| 25% | Business value: user, problem, cost of a failed run | AP lead. A crash mid-run means double-paid or skipped vendors. Duplicate payments can cost up to 1.5% of outgoing cash (IOFM); money that leaves is hard to recover. We measure $ duplicated without our fix. |
| 20% | End-to-end with error handling | Select -> check (Relate) -> human approval -> pay each -> remit -> reconcile. Payment API errors retried with a stable key; flagged invoices held, not paid. |
| 10% | Demo | Section 7 script. |
| 5% | Docs | README sections required by the Submission tab + demo video. |

Partner tools are optional; we use Nasiko (deploy + traces) and Relate (vendor/invoice graph) because they do real work. No CrewAI.

---

## 2. User, problem, cost

- **User:** accounts-payable lead running a weekly payment run (20 approved invoices due).
- **Problem:** the payment run is the last point a mistake can be stopped; once money leaves, recovery depends on the vendor cooperating. An AI agent running it can be killed mid-run (pod eviction, deploy, crash). Without durability: the run restarts, vendors paid twice or the run is abandoned. With durability but no exactly-once guard: the payment that was in flight when the pod died gets sent again.
- **Cost (measured, never invented):** $ duplicated and invoices skipped per crash point without the guard (from our crash sweep); seconds to recover with Diagrid. Context number (cite): duplicate payments can cost up to 1.5% of outgoing cash (IOFM, via Corpay).
- **Success:** every invoice paid exactly once, flagged ones held, at any kill moment.

---

## 3. The agent

**Base:** fork the Nasiko x Diagrid demo `github.com/nasiko-ankit/brief-graph-diagrid` (Python, A2A on port 8000, LangGraph, Diagrid Catalyst durable mode, Nasiko state store, Relate graph file, OTel, `CRASH_AT_STEP`). Credit it in the README; list what we built today.

**Flow (two runs, like the base repo's two runs with a human choice between them):**

Run 1 (triggered by: "Prepare this week's payment run"):
1. `select`: load approved, due invoices (20 synthetic) from seed data.
2. `check`: Relate graph queries per invoice: (a) duplicate invoice (same vendor + amount + similar invoice number, or already paid), (b) vendor bank account shared with another vendor, (c) invoice already in another batch. Flag, don't pay.
3. `propose`: LLM writes a short run summary: N to pay, $ total, M held with reasons. Ask the human: "Approve paying N invoices ($X)? reply approve / cancel".

Run 2 (after "approve"):
4. `pay:<invoice>`: one durable activity per invoice. Calls a sandbox "bank" (Nasiko state store) with idempotency key = run_id + invoice_id; the bank refuses a repeat and returns the original confirmation. ~1-2 s each so the kill is easy to land.
5. `remit:<invoice>`: remittance email to the vendor (outbox in the state store), same key pattern.
6. `reconcile`: compare paid vs approved: paid exactly once, none skipped, held ones untouched. Reply with a ledger table: each step, which pod ran it, attempt, "replayed after restart" flags, dedup hits.

**State that must survive the pod:** Diagrid Catalyst (workflow state) + Nasiko state store (bank ledger, outbox, job record). Relate graph = read-only seed data baked into the image (vendors, bank accounts, invoices, past payments).

**Traces (Nasiko Sessions):** span per step with `diagrid.instance_id`, step, invoice, attempt, pod name, `resumed_from_saved_state`, `dedup_hit`. After a kill, the judge sees pod A's spans stop and pod B's continue the same instance at the next invoice; a retried payment shows `dedup_hit=true` instead of a second payment.

**Exactly-once switch:** env `EXACTLY_ONCE=on|off`. Off = naive bank call (used only in the local crash sweep to measure the cost).

**Crash injection:** extend `CRASH_AT_STEP` to `CRASH_AT=<step>[:<invoice>]:<before|after_effect>`, e.g. `pay:INV-007:after_effect` = crash right after the bank accepted the payment but before the activity returns (the dangerous window).

---

## 4. Crash sweep (the proof, ~30-45 min, local only)

Script runs a full payment run locally against Catalyst (or local Dapr) for each crash point: every step x {before, after_effect} (pay/remit sampled on 3 invoices: first, middle, last), with EXACTLY_ONCE on and off. Oracle per run: completed, each invoice paid exactly once, none skipped, held invoices unpaid, final $ total correct. Output `runs/<ts>.json` + a results table: crash points tested, correct finishes, duplicated $ and skipped invoices (off vs on), recovery seconds. Optionally write results into a second Relate file (Run)-[:CRASHED_AT]->(Step), (Run)-[:VIOLATED]->(Check).

Line for the pitch: "You'll kill it at one moment. We killed it at every crash point first."

---

## 5. Timeline (start 11:50)

| Time | Block | Done when |
|---|---|---|
| 11:50-12:20 | B0 setup + run base repo locally | base agent answers locally; Catalyst project + app ID exist |
| 12:20-1:00 | B1 deploy base repo to Nasiko, kill pod, see resume + traces | **de-risked the 40% on their cluster** |
| 1:00-2:00 | B2 build PayRun on the base | full run locally, approve, pays 17, holds 3 |
| 2:00-2:30 | B3 deploy PayRun, live kill x2 (during pay loop, during approval wait) | resumes, exactly once, traces visible |
| 2:30-3:00 | B4 crash sweep | results table from saved run |
| 3:00-3:35 | B5 README + demo video | video shows run ID, completed step, kill, outcome |
| 3:35-3:50 | Submit on HackerSquad | "Entered for judging" receipt |
| after | Rehearse 3-min demo x2; backup video + run-history screenshot | |

**Cut order if behind:** remit step -> sweep reduced to `pay` only -> shared-bank-account check (keep duplicate check) -> LLM summary becomes a template. **Never cut:** live kill on Nasiko with same-run resume, exactly-once payments, README + video + submit by 3:50.

---

## 6. Things only you can do (not Claude Code)

- `diagrid login` and `diagrid whoami` (browser sign-in); create the Catalyst project if the script asks.
- Nasiko account: https://app.nasiko.com/?promo=NASIKOHACK ; get the Nasiko host URL for `nasiko connect` from the organizers.
- Set secrets with `nasiko secrets set` (Catalyst endpoint/token). Never paste tokens into chat.
- Local LLM key for local runs: fix the 401 key (new key at console.anthropic.com) or use an OpenAI key; deployed agents use Nasiko's LLM router (no key in the agent).
- Ask organizers: where's the pod killer, and how do judges trigger our run (nasiko chat?).

---

## 7. Demo script (3 min)

1. (20 s) "Priya runs accounts payable. Every Friday an agent pays 20 vendors. The payment run is the last point a mistake can be stopped; once money leaves, it's gone."
2. (30 s) Start the run in Nasiko. Relate holds 3 invoices: a duplicate invoice, a vendor sharing another vendor's bank account. Approve 17 ($X).
3. (50 s) Payments flow. **Kill the pod** at invoice 7 (or the judges do). Traces stop. New pod: same Diagrid run ID, continues at invoice 8; invoice 7 shows `dedup_hit` instead of a second payment. Reconcile: 17 paid exactly once, 0 skipped, 3 held.
4. (40 s) Proof: "You killed it at one moment; we killed it at every crash point." Table: without the guard, N of M crash points double-paid $Y; with it, 0. Recovery in S seconds.
5. (20 s) Production fit: same pattern for any real payment API with idempotency keys; known limits.

## 8. Judge Q&A

- Isn't the dedup Diagrid's job? Diagrid guarantees completed steps aren't re-run and the run finishes; an in-flight step is retried (at-least-once). Exactly-once payments need a stable key at the bank. We do both and prove it.
- Real banks? Same: pass run_id + invoice_id as the provider's idempotency key; our bank is a sandbox.
- Why Relate? Duplicate invoices and shared bank accounts are relationship questions (vendor -> account <- other vendor).
- Not tested: Catalyst outage, double crash during recovery (sampled only), real bank partial failures.
