# Paying the same invoices again in a new run: before and after

This is the README's **crack 3** (a second approved run pays again).

## Before (Nasiko, deployed 0.2.4/0.2.5, idempotency key = batch id + invoice id)

Each approved run gets a new batch id, so its keys are new and nothing stops it from paying again.
On Nasiko the same 17 sandbox invoices were paid in **3 batches**:

| Session | Batch | Evidence | Paid |
|---|---|---|---|
| ses_e596feb36b5c4feea23e3bb815251f19 | payrun-ses_e596…-1bd2311d | [nasiko_happy_path.md](nasiko_happy_path.md) (reply: 17 paid once, $44,850.50) | 17 |
| ses_fecbc9d8470446228564900296440daa | payrun-ses_fecbc9d8…-d639bbb7 | [live/nasiko_run2_ses_fecbc9d8.txt](live/nasiko_run2_ses_fecbc9d8.txt) (reply: 17 paid once, $44,850.50) | 17 |
| ses_3865d8c38220451eae89c56eeae7bd7b | payrun-ses_3865…-5eda166c | [nasiko_kill_a.md](nasiko_kill_a.md) (Catalyst COMPLETED; log-based, no reply) | 17 (not confirmed from the store) |

Each reply says "paid once" because reconcile only looks at its own batch.

## Fix (local only, not deployed to Nasiko)

- **Executor / bank** ([src/bank.py](../src/bank.py) `pay`, `_claim`, `paid_elsewhere`): before paying,
  the bank claims `paid/<invoice id>` for this batch (create-only). If another batch holds the claim,
  nothing is sent and the step returns "skipped: already paid in <batch>, <payment id>". A re-run of the
  same batch still finds its own claim and gets the usual dedup hit. Remit skips invoices this batch did
  not pay. Reconcile counts them as `held_already_paid`.
- **Coordinator check** ([src/steps.py](../src/steps.py) `check`, [src/handoff.py](../src/handoff.py)
  `lookup_paid`): the bank is in the executor's state store, so `check` asks the executor
  (`payrun.paid_lookup` A2A message). Invoices any batch already paid are held with the reason
  "already paid in <batch>, <payment id>".
- With `EXACTLY_ONCE=off` neither guard runs.
- Tests: 34 pass, 3 of them new: another batch gets the original payment, the executor skips and holds,
  and a second approved run pays nothing.

## After (local, two agents over A2A, in-process mode, one bank)

In-process, not durable: the local durable setup shares Catalyst App IDs with the Nasiko agents, and
the Nasiko kill (a) coordinator workflow was still RUNNING. Bank delay 0.2 s.

| Run | Conversation | Batch | Prepare reply | Result | File |
|---|---|---|---|---|---|
| 1 | ctx-22a665d1 | local-6344ea28 | Held (3), approve paying 17 invoices ($44,850.50) | 17 paid once, 0 skipped, 3 held; $44,850.50 of $44,850.50; held_already_paid 0 | [20261211T221205Z-crack3-run1.json](20261211T221205Z-crack3-run1.json) |
| 2 | ctx-a177bd17 | local-fad6fd1e | Held (20), approve paying 0 invoices ($0.00); 17 reasons "already paid in local-6344ea28, SBX-PAY-…" | 0 paid, 0 skipped, 20 held; $0.00 of $0.00; held_already_paid 17 | [20261211T221208Z-crack3-run2.json](20261211T221208Z-crack3-run2.json) |

From the stores ([20261211T221212Z-crack3-after-run2-kv.json](20261211T221212Z-crack3-after-run2-kv.json)):
local-6344ea28 accepted 1, paid 17, remitted 17, 4,485,050 cents. local-fad6fd1e accepted 1, paid 0,
remitted 0. **Across both batches every one of the 17 invoices has exactly 1 payment.**

Run 2 was approved anyway (the driver always approves). The executor received an empty batch and
reported "0 of 0 invoices paid", so the executor's skip path was not exercised by this end-to-end run;
it is covered by the unit test.

## Not done

- Not deployed to Nasiko: the agents there still run 0.2.5 without this fix.
- Not run durably on Catalyst.
- A run with 0 invoices still asks "Approve paying 0 invoices ($0.00)?"; it could just say there is nothing to pay.
