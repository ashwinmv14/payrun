"""CRASH_AT exits once per job and crash point, and never without the setting."""

from __future__ import annotations

import pytest

from crash import CRASH_ENV, CRASH_EXIT_CODE, maybe_crash, parse
from store import MEMORY


class Exited(Exception):
    pass


def fake_exit(code: int) -> None:
    raise Exited(code)


@pytest.fixture(autouse=True)
def clean_store():
    MEMORY.clear()
    yield
    MEMORY.clear()


def test_parse():
    assert parse("pay:INV-007:after_effect") == ("pay:INV-007", "after_effect")
    assert parse("check:before") == ("check", "before")
    assert parse("") is None
    with pytest.raises(ValueError):
        parse("pay:INV-007")


async def test_the_chosen_point_exits_once_then_runs_normally_after_the_restart():
    env = {CRASH_ENV: "pay:INV-007:after_effect"}
    await maybe_crash(MEMORY, "job-1", "pay:INV-007", "before", env=env, exit_process=fake_exit)
    await maybe_crash(MEMORY, "job-1", "pay:INV-006", "after_effect", env=env, exit_process=fake_exit)
    with pytest.raises(Exited) as exited:
        await maybe_crash(MEMORY, "job-1", "pay:INV-007", "after_effect", env=env, exit_process=fake_exit)
    assert exited.value.args == (CRASH_EXIT_CODE,)
    await maybe_crash(MEMORY, "job-1", "pay:INV-007", "after_effect", env=env, exit_process=fake_exit)


async def test_a_step_without_invoice_matches_the_first_invoice_step_only():
    env = {CRASH_ENV: "pay:before"}
    with pytest.raises(Exited):
        await maybe_crash(MEMORY, "job-1", "pay:INV-001", "before", env=env, exit_process=fake_exit)
    await maybe_crash(MEMORY, "job-1", "pay:INV-002", "before", env=env, exit_process=fake_exit)


async def test_another_job_crashes_again_and_an_unset_switch_never_exits():
    env = {CRASH_ENV: "check:before"}
    with pytest.raises(Exited):
        await maybe_crash(MEMORY, "job-1", "check", "before", env=env, exit_process=fake_exit)
    with pytest.raises(Exited):
        await maybe_crash(MEMORY, "job-2", "check", "before", env=env, exit_process=fake_exit)
    await maybe_crash(MEMORY, "job-3", "check", "before", env={}, exit_process=fake_exit)


async def test_a_crash_is_recorded_in_the_run_ledger_once_with_its_time_and_pod():
    env = {CRASH_ENV: "pay:INV-007:after_effect"}
    with pytest.raises(Exited):
        await maybe_crash(MEMORY, "job-1", "pay:INV-007", "after_effect", env=env, exit_process=fake_exit)
    await maybe_crash(MEMORY, "job-1", "pay:INV-007", "after_effect", env=env, exit_process=fake_exit)
    entries = (await MEMORY.get("ledger/job-1"))[0]["entries"]
    assert [e["step"] for e in entries] == ["crash"]
    assert "pay:INV-007" in entries[0]["result"] and entries[0]["at"].endswith("Z") and entries[0]["host"]
