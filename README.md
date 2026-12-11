# PayRun: a payment run that survives a crash and pays each invoice once

Built Dec 11, 2026 for the Nasiko × Diagrid hackathon, on top of
[nasiko-ankit/brief-graph-diagrid](https://github.com/nasiko-ankit/brief-graph-diagrid) (see [Credits](#credits)).

## Problem and result

Accounts payable's weekly payment run is a long job with real side effects: pick the due invoices,
check them for problems, get a human's approval, pay each invoice at the bank, send remittances,
reconcile. If the process dies halfway, two things can go wrong: the run is lost (someone has to
work out by hand what was paid), or it is re-run from the top and some vendors get paid twice.

PayRun is two A2A agents:

- **Coordinator** (`payrun-ashwinkumar`): select → check (3 graph queries) → propose and ask for
  approval → hand the approved batch to the executor → reconcile.
- **Executor** (`payrun-executor-ashwinkumar`): accept the batch once → pay each invoice → remit each
  invoice → report a bank statement.

Each agent's run is a **Diagrid Catalyst** durable workflow, one activity per step and per invoice.
Every side effect carries an idempotency key, so a step that Catalyst re-runs after a crash finds its
earlier result instead of paying again. **Diagrid makes the run finish; our keys make each payment
happen once.**

Result on the seed data (20 due invoices, $60,435.50): **17 paid once, 0 skipped, 3 held**: INV-005
(duplicate of already-paid INV-008), INV-011 (already in open batch BATCH-1201), INV-016 (vendor shares
a bank account with another vendor). Paid $44,850.50 of $44,850.50 expected, on Nasiko
([runs/nasiko_happy_path.md](runs/nasiko_happy_path.md)) and locally.

The bank and the remittance outbox are sandboxes, and all data is synthetic.

## Top cracks we found in our own payment run

We attacked our own run. Each crack has its evidence in `runs/`.

### 1. Crash after the bank accepted a payment → a retry would pay twice → fixed with an idempotency key

Activities are at-least-once. If the executor dies after the bank accepted INV-007 but before the
activity reported back, Catalyst runs `pay:INV-007` again on the new process. Without a guard
that pays INV-007 twice; the `EXACTLY_ONCE=off` switch shows this in the tests.
Fix: idempotency key = batch id (the coordinator's Catalyst instance id) + invoice id. The bank checks it
before writing and returns the original confirmation.

- **Local, two agents, durable on Catalyst, double crash** (coordinator at `handoff:after_send`, executor
  at `pay:INV-007:after_effect`), [runs/20261211T202843Z-2agents-durable-crash.json](runs/20261211T202843Z-2agents-durable-crash.json)
  (executor ledger rows; host name shortened to "local"):

  | # | Step | Pod (process) | Attempt | Resumed after restart | Dedup hit | Result |
  |---|---|---|---|---|---|---|
  | 5 | pay:INV-006 | local (1e925b) | 1 | | | paid SBX-PAY-A717EAE818 $760.50 |
  | 6 | pay:INV-007 | local (db74c9) | 2 | yes | yes | already paid, original confirmation SBX-PAY-D9AD9ED28A $5,400.00 |
  | 7 | pay:INV-008 | local (db74c9) | 1 | yes | | paid SBX-PAY-0CF15CB865 $1,820.00 |

  The store snapshot ([runs/20261211T202849Z-2agents-durable-crash-kv.json](runs/20261211T202849Z-2agents-durable-crash-kv.json))
  shows all 17 invoices paid ×1 and remitted ×1, the batch accepted once, 1 dedup hit (`pay:INV-007`)
  and two executor processes (1e925b → db74c9). The result was delivered 42.96 s after the cut.
- **On Nasiko** (executor uploaded with `CRASH_AT=pay:INV-007:after_effect`), [runs/nasiko_kill_a.md](runs/nasiko_kill_a.md).
  This is log-based evidence: `step pay:INV-007 … done (attempt 2, dedup True)` at 21:44:09 UTC, then
  INV-008 to INV-010, and Catalyst reports the executor run COMPLETED. The ledger for this run could not
  be read (see crack 4).

### 2. Handoff during a double crash → coordinator gave up → fixed with a same-key retry for up to 10 min

The coordinator's handoff sends the batch to the executor. In our first local double-crash run, the
re-run handoff hit the executor while it was itself restarting. Catalyst's retry policy (3 attempts,
1 s then 2 s apart) ran out within seconds, and the coordinator's workflow failed.
The executor still paid all 17 invoices once ([runs/20261211T202738Z-2agents-durable-crash-attempt1-kv.json](runs/20261211T202738Z-2agents-durable-crash-attempt1-kv.json):
accepted 1, 5 handoff sends). But the user got "could not be resumed"
([runs/20261211T202636Z-2agents-durable-crash.json](runs/20261211T202636Z-2agents-durable-crash.json)).
Fix: the handoff re-sends **the same batch id** every 2 s for up to 10 minutes. The executor accepts a
batch id once and answers every repeat with the batch's status. The re-run passed (crack 1's run:
15 handoff sends, accepted once, 14 repeats answered from the store). Local only.

### 3. Running the batch twice (new session or "refresh") → paid twice → fixed locally, not deployed

The idempotency key is per batch, and each approved run gets a new batch id. Two separate approved runs
therefore pay the same invoices again. On Nasiko today, the happy-path session
([runs/nasiko_happy_path.md](runs/nasiko_happy_path.md), batch `…-1bd2311d`) and a second session
([runs/live/nasiko_run2_ses_fecbc9d8.txt](runs/live/nasiko_run2_ses_fecbc9d8.txt), batch `…-d639bbb7`)
each paid the same 17 sandbox invoices; each reply says "paid once" because it reconciles its own batch.
The kill (a) batch (`…-5eda166c`) paid them a third time (Catalyst COMPLETED; log-based).
Fix, **local only, not deployed to Nasiko**:
- The bank claims each invoice for one batch (`paid/<invoice>`, create-only), so another batch skips it
  with "already paid in <batch>, <payment id>".
- The coordinator's `check` asks the executor which invoices are already paid and holds them.

Locally, run 1 paid 17. Run 2, in a new conversation against the same bank, held all 17 with their
original payment ids and paid $0.00 (`held_already_paid 17`). The store shows each invoice paid exactly
once across both batches. See [runs/crack4_before_after.md](runs/crack4_before_after.md).

### 4. Conversation closed → Nasiko's agent proxy returns 403 mid-run → money correct, result stuck (known limit)

On Nasiko an agent calls another through the platform proxy (`/api/agents/<id>/`, Bearer = its own
gateway token). The proxy only allows the call inside a live conversation (the `traceparent` must name
a live flow). The coordinator polls the executor after the approve turn has ended, so its polls got
**403**. In kill (a) the executor finished (Catalyst COMPLETED), but the coordinator logged 236 lines
containing 403 in two minutes and the chat kept saying "still finishing after a restart"
([runs/nasiko_kill_a.md](runs/nasiko_kill_a.md)). In the happy path the result came back within the
approve turn, so the polls stayed inside a live conversation.

## Diagrid integration

- **[src/durable.py](src/durable.py)**: `CatalystRunner` runs each agent's LangGraph as a Catalyst workflow via
  `diagrid.agent.langgraph.DaprWorkflowGraphRunner`. Each node is an activity with a retry policy, and
  `exists()` / `get_workflow_state` find a run again after a restart. Each agent has its own App ID:
  `payrun-agent` (coordinator) and `payrun-executor`.
- **[src/graph.py](src/graph.py)**: the coordinator graph (select, check, propose, handoff, reconcile). Its
  run id `payrun-<session>-<8 hex>` is the Catalyst instance id and also the batch id.
- **[src/batch.py](src/batch.py)**: the executor graph, one activity per invoice (`pay_INV-001` …
  `remit_INV-020`, `report`). Its run id is `exec-<batch id>`. The batch is accepted once (state store, create-only).
- **[src/steps.py](src/steps.py)**: `run_step` (attempt counter, crash points, ledger row and OTel span per
  step), the step bodies, the handoff with its same-key retry, and reconcile's checks.
- **[src/bank.py](src/bank.py)**: sandbox bank and outbox. Writes are compare-and-swap, and the
  idempotency key is checked before writing.
- **[src/crash.py](src/crash.py)**: `CRASH_AT=<step>[:<invoice>]:<before|after_effect|after_send>`
  exits the process once per job, and writes a `crash` row to the ledger.

**Which recovery step:** when the executor dies inside `pay:INV-007` after the bank accepted it,
Catalyst replays the completed activities (pay:INV-001 … INV-006) from history without running them. It
re-runs only the in-flight activity, `pay:INV-007`, on the new process. That re-run is attempt 2, and
the bank returns the original confirmation (dedup hit). The run continues at INV-008 under the same
instance id.

## Run and recovery steps

**Prerequisites:** Python 3.13 (what we tested with), and a Diagrid Catalyst project with two App IDs. `.env` holds
`DAPR_HTTP_ENDPOINT`, `DAPR_GRPC_ENDPOINT`, `DAPR_API_TOKEN` (coordinator) and `EXECUTOR_DAPR_API_TOKEN`.
For Nasiko you also need the Nasiko CLI, logged in. No LLM key is needed: `propose` falls back to a
template summary.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q                       # 34 tests
```

**Local, two agents, durable, with crashes:**

```bash
ROLE_CRASH_AT=pay:INV-007:after_effect scripts/serve_local.sh executor runs/kv/executor.log durable &    # port 8001
ROLE_CRASH_AT=handoff:after_send scripts/serve_local.sh coordinator runs/kv/coordinator.log durable &      # port 8000
COORDINATOR_CRASH_AT=handoff:after_send EXECUTOR_CRASH_AT=pay:INV-007:after_effect \
  .venv/bin/python scripts/drive.py --label 2agents-durable-crash   # prepare, approve, then "status" until delivered
                                                                    # (the *_CRASH_AT vars only label the saved run)
.venv/bin/python scripts/inspect_kv.py 2agents-durable-crash         # per-invoice counts from the stores
```

`serve_local.sh` restarts the process when it exits, like a pod's restart policy.

**Sample input:** "Prepare this week's payment run", then "approve" (or "cancel").

**Interrupt and restart:**
- Locally: the `CRASH_AT` points above. You can also kill the agent's process; `serve_local.sh` brings it back.
- On Nasiko: upload with `-e CRASH_AT=pay:INV-007:after_effect` (the container exits once and is
  restarted), or run `nasiko restart <agent>`.

**On Nasiko:**

```bash
scripts/package.sh executor && nasiko upload dist/executor --name payrun-executor-<you> -v <ver> --port 8000 -e PAYRUN_ROLE=executor
scripts/package.sh coordinator && nasiko upload dist/coordinator --name payrun-<you> -v <ver> --port 8000 -e PAYRUN_ROLE=coordinator
.venv/bin/python scripts/set_secrets.py <role> <agent>   # DAPR_* from .env, never printed; coordinator also EXECUTOR_AGENT_ID
nasiko chat -a payrun-<you> --new                        # prepare, then approve
```

**How to identify the same run:** the reply's last lines name the coordinator run
`payrun-<session>-<hex>` and the executor run `exec-payrun-<session>-<hex>`. Both are Catalyst instance
ids, and the same id continues after the restart. The ledger shows each step's process (pod and boot
id), its attempt number, "Resumed after restart" and "Dedup hit". OTel spans carry `diagrid.instance_id`,
`batch_id`, both instance ids, `attempt`, `pod` and `dedup_hit`. `scripts/end_workflow.py <id> [--executor] --check`
prints a run's Catalyst status.

## Evidence

Everything is in [runs/](runs/):

| File | What it shows |
|---|---|
| [nasiko_happy_path.md](runs/nasiko_happy_path.md) | Nasiko, both agents durable: 17 paid once, 0 skipped, 3 held, batch accepted once, 14 repeat sends, both ledgers |
| [nasiko_kill_a.md](runs/nasiko_kill_a.md) | Nasiko executor crash after INV-007: dedup on re-run (log-based), Catalyst COMPLETED, coordinator 403s |
| [20261211T202843Z-2agents-durable-crash.json](runs/20261211T202843Z-2agents-durable-crash.json) + [-kv](runs/20261211T202849Z-2agents-durable-crash-kv.json) | Local double crash: same run resumed on new processes, INV-007 dedup, 17 × 1 paid and remitted, 42.96 s |
| [20261211T202636Z-2agents-durable-crash.json](runs/20261211T202636Z-2agents-durable-crash.json) + [attempt1-kv](runs/20261211T202738Z-2agents-durable-crash-attempt1-kv.json) | Crack 2 before the fix: run lost, money still correct |
| [20261211T202553Z-2agents-durable.json](runs/20261211T202553Z-2agents-durable.json), [inprocess runs](runs/) | Local runs without crashes |
| [crack4_before_after.md](runs/crack4_before_after.md) | Crack 3 before (same 17 paid in 3 Nasiko batches) and after (local: run 2 holds 17, pays $0.00) |
| [live_kills.md](runs/live_kills.md), [live/](runs/live/) | Deploy notes, Nasiko transcripts, the unfired log-watcher attempt |

## How repeated actions are handled

| Repeated action | Why it repeats | What makes it happen once |
|---|---|---|
| Bank payment | Catalyst re-runs an in-flight `pay` activity | Key batch id + invoice id, checked before writing; a repeat returns the original confirmation (dedup hit) |
| Remittance email | Re-run of `remit` | Same key in the outbox |
| Batch handoff | The coordinator re-sends to poll, and after its own crash | Executor creates `batch/<id>` with If-Match 0; a repeat returns the status (counted as `executor_accept_repeats`) |
| A whole new run | User starts another session | Local only: the bank's per-invoice claim skips it, and `check` holds it as "already paid in <batch>, <payment id>" (crack 3; not deployed) |

Reconcile fails the run unless no invoice was paid twice, none was skipped, no held invoice was paid,
the amount paid equals the amount expected, each invoice was remitted once and the batch was accepted
exactly once. Its metrics are in the reply and on the span.

## Relate and Nasiko usage

- **Relate** ([src/graphdb.py](src/graphdb.py), [docs/graph.html](docs/graph.html)): a read-only seed graph
  (`src/data/payrun.rl`, built by `scripts/build_graph.py`) of 12 vendors, bank accounts, 20 invoices,
  5 past payments and an open batch. `check` runs Cypher queries for duplicates of paid invoices,
  invoices in another open batch, and vendors sharing a bank account. Those three are the held invoices.

  ![Relate seed graph](docs/graph.png)

- **Nasiko**:
  - Both agents are deployed with `nasiko upload` (A2A, AgentCards).
  - The approve/cancel question is a human-in-the-loop pause in `nasiko chat`.
  - The **Nasiko state store** keeps the sandbox bank ledger, outbox, batch records, job records and
    step ledgers, so nothing important lives in the container.
  - Agent-to-agent handoff goes through the **Nasiko agent proxy** (gateway token).
  - OTel spans are exported to Nasiko's collector. We did not check how they appear in Nasiko Sessions.
  - Nasiko's injected LLM settings are used for the summary.

## Credits

- Base: **[nasiko-ankit/brief-graph-diagrid](https://github.com/nasiko-ankit/brief-graph-diagrid)**
  (commit 5cbd9d3, v1.1.6, copied without history). We kept its durable runner, Nasiko state-store
  client, Relate helpers, telemetry, A2A executor/request handler, crash switch and test setup.
- Licences: that repo has no LICENSE file. Its dependencies include `diagrid` (BUSL-1.1) and
  `relate-db` (Apache-2.0). Details in [CREDITS.md](CREDITS.md).
- **Built today (Dec 11):**
  - the payment domain: seed data, Relate graph and checks
  - the two-agent design: coordinator, executor, A2A batch handoff with same-key retry, accept-once
  - the sandbox bank and outbox with idempotency keys and `EXACTLY_ONCE=off`
  - per-invoice activities, reconcile and metrics
  - `CRASH_AT` points, ledger and spans
  - Nasiko packaging, secrets and proxy routing
  - drive/inspect/end-workflow scripts, tests, and the runs in `runs/`

## Known limits

- Crack 3: fixed and tested locally (in-process mode) only. The Nasiko agents still run 0.2.5, where a second approved run pays again.
- Crack 4: a coordinator whose approve conversation has closed cannot reach the executor through Nasiko's proxy (403). Money is correct, but the result is not delivered.
- Kill (a) on Nasiko is verified only from logs and Catalyst status. The Nasiko CLI cannot read an agent's state store, so the per-invoice counts, the two process ids and the recovery time for that run were not checked.
- Not run on Nasiko: kills (b)–(d) (coordinator crash, double crash, kill while waiting for approval).
- Agent secrets on Nasiko apply only on a new upload, not on `nasiko restart`. Deleting a secret did not remove it from the next deployment.
- The Free plane parks idle agents (no "Always on"). Work Catalyst resumes for a parked agent waits until a request wakes it.
- On Nasiko the injected LLM returned an empty summary, so the template was used.
- Nasiko's log search showed the executor's `report` line more than once, with new timestamps, after the run completed. Not investigated. The happy-path bank statement shows 17 of 17 invoices paid.
