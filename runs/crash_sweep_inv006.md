# Local crash sweep around INV-006 (Dec 11, 16:49–16:53 PST)

**Local only. The Nasiko deployment was not touched.** Both agents ran on this laptop
(`scripts/serve_local.sh <role> <log> durable`, restart loop like a pod's restart policy) against
**separate Catalyst App IDs made for this sweep: `payrun-agent-test` (coordinator) and
`payrun-executor-test` (executor)**, so these local workers could not pick up Nasiko runs on
`payrun-agent` / `payrun-executor`. Test tokens were loaded from an env file outside the repo
(`PAYRUN_ENV_FILE`, new optional override in `serve_local.sh`). Each case started from a fresh, empty local
bank/outbox/job store (previous sqlite files moved aside). One full run per case: 20 invoices, 17 to pay,
3 held, approved by the driver (`scripts/drive.py`).

## Results

| Case | Crash point | INV-006 attempts | Dedup hit? | Each invoice paid once? | Emails once? | Batches accepted | Verdict | Recovery (s) |
|---|---|---|---|---|---|---|---|---|
| A | executor `pay:INV-007:before` (INV-006 paid and saved, INV-007 not started) | pay 1, remit 1 | no (pay:INV-007 re-ran with no earlier effect, attempt 2) | yes, 17/17 × 1 | yes, 17 × 1 | 1 | PASS | 13.9 |
| B | executor `remit:INV-006:after_effect` | pay 1, remit 2 | yes, `remit:INV-006` ("already queued", same mail id) | yes, 17/17 × 1 | yes, 17 × 1 | 1 | PASS | 6.9 |
| C | executor `pay:before` = first pay step (`pay:INV-001`), right after accepting the batch | pay 1, remit 1 | no (pay:INV-001 re-ran with no earlier effect, attempt 2) | yes, 17/17 × 1 | yes, 17 × 1 | 1 | PASS | 21.0 |
| D | coordinator `handoff:after_send` + executor `pay:INV-006:after_effect` | pay 2, remit 1 | yes, `pay:INV-006` ("already paid", original confirmation) | yes, 17/17 × 1 | yes, 17 × 1 | 1 | PASS | executor 7.4; coordinator handoff re-run recorded at +41.6 |

All four: paid total 4,485,050 cents ($44,850.50) in every run, job status `done`, one batch in the executor store.

**Recovery seconds** = ledger time of the crash row to ledger time of the re-run step completing on the
restarted process (includes the 1 s restart sleep, process boot and Catalyst re-dispatching the activity).
For D's coordinator the 41.6 s is crash → the re-run handoff step finishing; that step only finishes once the
executor's whole run is done, so it is not a pure restart time.

## Raw numbers per case (from the stores, `scripts/inspect_kv.py`)

| Case | handoff send attempts | send failures | executor accept repeats | handoff activity runs | executor processes |
|---|---|---|---|---|---|
| A | 22 | 4 | 17 | 1 | 2 |
| B | 20 | 4 | 15 | 1 | 2 |
| C | 26 | 3 | 22 | 1 | 2 |
| D | 18 | 3 | 14 | 2 | 2 |

Repeat sends were all answered without a second accept (`batch_accepted_count` = 1 every time).

## Notes / not tested
- No new crash point was added: case A uses the existing `before` point of `pay:INV-007`, which fires after
  `pay:INV-006` has completed and been recorded, before INV-007's bank call. Case C uses `pay:before`
  (first pay step of the job); nothing else runs in the executor between accept and the first pay step.
- The crash is a process `os._exit` on a laptop, not a pod kill on Nasiko. One run per case only.
- Did not look into why 3–4 handoff sends fail per run; recorded as-is.

## Evidence
- Transcripts with ledger tables: `runs/20261212T005016Z-sweep-A.json`, `runs/20261212T005114Z-sweep-B.json`,
  `runs/20261212T005224Z-sweep-C.json`, `runs/20261212T005321Z-sweep-D.json`
- Store snapshots: `runs/20261212T005017Z-sweep-A-kv-kv.json`, `runs/20261212T005114Z-sweep-B-kv-kv.json`,
  `runs/20261212T005224Z-sweep-C-kv-kv.json`, `runs/20261212T005321Z-sweep-D-kv-kv.json`
- Process logs (gitignored, local): `runs/kv/sweep-{A,B,C,D}/`
