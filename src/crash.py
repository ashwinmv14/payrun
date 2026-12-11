"""A test switch that kills the agent's process once, at a chosen point of a chosen step.

    CRASH_AT=<step>[:<invoice>]:<before|after_effect|after_send>

    CRASH_AT=check:before                 exit when `check` starts
    CRASH_AT=pay:INV-007:after_effect     exit right after the bank accepted INV-007's payment,
                                          before the activity returns (the dangerous window)
    CRASH_AT=pay:after_effect             the first pay step of the job
    CRASH_AT=handoff:after_send           coordinator: exit after the batch was sent to the
                                          executor, before the handoff is recorded

The process exits at once (os._exit), as an OOM kill or a lost node would. The pod restarts and
Catalyst resumes the workflow on the new process; the interrupted activity runs again there.

"Once" is per job and crash point, recorded in the platform's state store before the process exits,
so the re-run on the new process goes through instead of crashing again. Without the setting the
switch does nothing.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping

import ledger
import telemetry
from store import Kv, KvConflict

CRASH_ENV = "CRASH_AT"
CRASH_EXIT_CODE = 1
WHEN = ("before", "after_effect", "after_send")

log = logging.getLogger("payrun.crash")


def parse(spec: str) -> tuple[str, str] | None:
    """(step, when) from a CRASH_AT value; step may be `pay` or `pay:INV-007`. None when unset."""
    spec = spec.strip()
    if not spec:
        return None
    step, _, when = spec.rpartition(":")
    if when not in WHEN or not step:
        raise ValueError(f"{CRASH_ENV}={spec!r}: expected <step>[:<invoice>]:<before|after_effect|after_send>")
    return step, when


def matches(target: str, step: str) -> bool:
    return step == target or (":" not in target and step.startswith(f"{target}:"))


def _key(job_id: str, target: str, when: str) -> str:
    return f"crash/{job_id}/{target}/{when}"


async def maybe_crash(kv: Kv, job_id: str, step: str, when: str, *, env: Mapping[str, str] | None = None,
                      exit_process: Callable[[int], None] = os._exit) -> None:
    """Exit the process if CRASH_AT names this step and point and this job has not crashed there."""
    chosen = parse((env if env is not None else os.environ).get(CRASH_ENV, ""))
    if chosen is None:
        return
    target, at = chosen
    if at != when or not matches(target, step):
        return
    try:
        await kv.put(_key(job_id, target, at), {"boot": ledger.BOOT, "step": step, "at": ledger.now()},
                     if_match=0)
    except KvConflict:
        return  # this job already crashed here once; the re-run goes through
    # The crash is evidence too: its time and pod go in the run's ledger (state store), not only logs.
    await ledger.record(kv, job_id, {"step": "crash", "result": f"CRASH_AT={target}:{at}: process exiting "
                                     f"in step {step}", "attempt": 1})
    log.warning("CRASH_AT=%s:%s: exiting process %s at %s of step %s, job %s",
                target, at, ledger.BOOT, when, step, job_id)
    telemetry.flush()
    exit_process(CRASH_EXIT_CODE)
