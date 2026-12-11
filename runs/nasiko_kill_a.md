# Kill (a) on Nasiko: executor crash right after the bank accepted INV-007

**Verdict: payments PASS (log- and Catalyst-based); the run's result was not delivered** (Nasiko 403, below).
The ledger/state-store check asked for could not be done: the Nasiko CLI cannot read an agent's state
store, and the reply that would carry the executor's ledger never arrived.

## Setup

- Executor `payrun-executor-ashwinkumar` 0.2.5, uploaded with `-e CRASH_AT=pay:INV-007:after_effect`
  (exit right after the bank accepted INV-007, before the activity returns; fires once per job) and
  `-e PAY_DELAY_SECONDS=3`. Coordinator `payrun-ashwinkumar` 0.2.5 (no crash point). Both durable on
  Catalyst (App IDs payrun-executor / payrun-agent), exactly-once on.
- Session `ses_3865d8c38220451eae89c56eeae7bd7b`, prepared and approved by the user in `nasiko chat --new`.
- Batch / coordinator run `payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c`,
  executor run `exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c`.
- An earlier attempt with a log watcher that would `nasiko restart` the executor never fired
  (`nasiko logs -f` stopped delivering after 31 lines); that run (`ses_fecbc9d8…`) finished uncut.
  Its watcher log: `runs/live/kill_a_watch.log`.

## Evidence

**Catalyst (queried with `scripts/end_workflow.py <id> --check`, read-only):**

| Instance | App ID | Status | Read at (UTC) |
|---|---|---|---|
| exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c | payrun-executor | COMPLETED | 21:47:54 and 21:57:25 |
| payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c | payrun-agent | RUNNING (handoff retrying into 403) | 21:57:25 |

**Executor log lines (log-based evidence; read from `nasiko logs payrun-executor-ashwinkumar` at
21:47 UTC, copied verbatim; by 21:57 the Nasiko log search no longer returned them):**

```text
2026-12-11T21:43:29.930 INFO  [loki] accepted batch payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c (17 invoices) as run exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c
2026-12-11T21:44:09.928 INFO  [loki] step pay:INV-007 of run exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c done (attempt 2, dedup True)
2026-12-11T21:44:13.476 INFO  [loki] step pay:INV-008 of run exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c done (attempt 1, dedup False)
2026-12-11T21:44:16.808 INFO  [loki] step pay:INV-009 of run exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c done (attempt 1, dedup False)
2026-12-11T21:44:20.142 INFO  [loki] step pay:INV-010 of run exec-payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c done (attempt 1, dedup False)
```

Read: pay:INV-007 ran a second time (attempt 2) after the crash, and the sandbox bank answered with the
original payment (dedup True) instead of paying again; the run then went on to INV-008… (~3.3 s apart,
the 3 s PAY_DELAY_SECONDS). The crash line itself, the two process ids, the original confirmation id,
per-invoice counts and the recovery time were **not** captured (they are in the executor's state store
ledger, which we could not read).

**Coordinator log lines (log-based; read at 21:55 UTC):**

```text
2026-12-11T21:55:29.777 INFO  [loki] HTTP Request: POST http://10.24.0.15:8080/api/agents/d1747437-5f23-46a7-a4a3-879c51a42cb4/ "HTTP/1.1 403 Forbidden"
2026-12-11T21:55:29.805 WARN  [loki] handoff payrun-ses_3865d8c38220451eae89c56eeae7bd7b-5eda166c: executor handoff failed: HTTPStatusError: Client error '403 Forbidden' for url 'http://10.24.0.15:8080/api/agents/d1747437-5f23-46a7-a4a3-879c51a42cb4/'
```

In the 2 minutes before 21:55:20 the coordinator logged 236 lines containing 403. The coordinator polls
the executor by re-sending the batch; Nasiko's agent proxy only lets an agent call another agent inside a
live conversation (flow), and the approve turn's flow had ended, so every poll was refused. The chat kept
answering "still finishing after a restart" (`runs/live/nasiko_kill_a_ses_3865d8c3.txt`).

## Not verified

- Crash row / two executor process ids / original payment id for INV-007 (state store not readable).
- Every invoice paid ×1 and remitted ×1, 0 skipped: not confirmed for this batch from the store.
- Recovery seconds: not measured.
- Nasiko's log search also returned `step report … done` for this run several times with new
  timestamps (21:56:58, 21:57:05, 21:57:15) after Catalyst showed it COMPLETED; not investigated.
