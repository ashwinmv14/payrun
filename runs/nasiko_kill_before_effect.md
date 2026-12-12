# Nasiko kill point #1: executor crash at pay:INV-006 *before* the bank call — PASS

- Session `ses_29049c5a40a64fa3b379d99f569f7456`, batch / coordinator run
  `payrun-ses_29049c5a40a64fa3b379d99f569f7456-fde08442`, executor run `exec-payrun-ses_29049c5a40a64fa3b379d99f569f7456-fde08442`.
- Coordinator 0.2.6 (branch `demo-0.2.6`, `POLL_INTERVAL_SECONDS=8`); executor 0.2.8 (same code as 0.2.7)
  with `CRASH_AT=pay:INV-006:before` and `PAY_DELAY_SECONDS=2`. The request said `before_effect`; the code's
  point is `before` (exit when the step starts, before the bank call). `before_effect` would raise a
  ValueError in the first pay step.
- Full reply: [live/nasiko_kill_before_ses_29049c5a.txt](live/nasiko_kill_before_ses_29049c5a.txt) (from `nasiko history`).

## From the reply's ledger

| Check | Result |
|---|---|
| Crash row | `crash` at 00:53:00.831 UTC on process 6b4afa: "CRASH_AT=pay:INV-006:before: process exiting in step pay:INV-006" |
| New process | INV-006 onwards on process 684925 (same pod name `nasiko-d1747437-…`: the container restarted inside the pod) |
| INV-006 | attempt 2, resumed after restart, **no dedup hit**: paid SBX-PAY-E2953C6D49 $760.50 at 00:53:18.896 |
| Same run | executor run `exec-…-fde08442` before and after the crash |
| Payments | 17 paid once, 0 skipped, 3 held; $44,850.50 of $44,850.50; every approved invoice ×1, dedup hits 0 |
| Batch | accepted 1 time, 7 repeat sends answered from the state store |
| Coordinator calls | **8** handoff sends (`handoff_send_attempts 8`, failures 0): under Nasiko's 20 per conversation |
| Reply delivered | yes, in the approve turn |
| Recovery | 18.07 s from the crash row (00:53:00.831) to INV-006 done on the new process (00:53:18.896); this includes the 2 s pay delay |

## Timeline (UTC)

| Time | Event | Source |
|---|---|---|
| 00:52:50.292 | executor accepted the batch (≈ approve) | executor log line (log-based) |
| 00:52:53.205 | pay:INV-001 done (first payment), 2.9 s after accept | ledger |
| 00:52:53 → 00:53:00 | pay:INV-001 … INV-004, ~2.33 s apart | ledger |
| 00:53:00.831 | crash at pay:INV-006 (before the bank call) | ledger |
| 00:53:18.896 | pay:INV-006 attempt 2 done on the new process | ledger |
| 00:53:48.164 | pay:INV-020 done (last payment) | ledger |
| 00:53:55.264 | report: bank statement 17 of 17 paid | ledger |
| 00:54:01.179 | coordinator handoff done → reconcile 00:54:01.728 | ledger |

Accept → report 65.0 s; accept → coordinator handoff done 70.9 s (including the 18 s crash and restart).
Payment window: 00:52:53.2 → 00:53:48.2 (55.0 s with the crash). Without a crash, 17 pays at ~2.33 s is about 40 s.
