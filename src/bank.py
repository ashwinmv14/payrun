"""The sandbox bank and the remittance outbox, kept in the platform state store (store.py).

Nothing here moves real money or sends real mail. Each account record is one store key, and a
payment is one versioned (If-Match) write to it, so "the bank accepted the payment" is a single
atomic step, as it is at a real payment provider:

    bank/<run_id>/<invoice>     {"transfers": [{confirmation, idempotency_key, amount, ...}]}
    outbox/<run_id>/<invoice>   {"emails": [{message_id, idempotency_key, ...}]}

Idempotency key = Diagrid workflow instance id + invoice id. With EXACTLY_ONCE on (the default) a
call whose key the bank has already seen moves nothing and returns the original confirmation with
dedup_hit=True. EXACTLY_ONCE=off is the naive client, used only by the local crash sweep to measure
what a re-run activity costs without the key: every call is a new transfer.

The record lives outside the workflow history and outside the pod, so a payment that happened just
before the pod died is still there when Dapr runs the activity again on the new pod.

Test switches: BANK_DELAY_SECONDS (default 1.0) makes each call slow enough to land a kill;
BANK_FAIL=<invoice>:<n> makes the first n bank calls for that invoice fail (errors raise).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

import ledger
from store import Kv, KvConflict, incr, update

DEFAULT_DELAY_SECONDS = 1.0


class BankError(Exception):
    """The bank refused or failed the call; the caller raises so Dapr retries it."""


def exactly_once(env: Mapping[str, str] | None = None) -> bool:
    return (env if env is not None else os.environ).get("EXACTLY_ONCE", "on").strip().lower() != "off"


def idempotency_key(run_id: str, invoice_id: str) -> str:
    return f"{run_id}:{invoice_id}"


def _delay(env: Mapping[str, str]) -> float:
    """Seconds to sleep before each bank payment: PAY_DELAY_SECONDS, else BANK_DELAY_SECONDS."""
    raw = env.get("PAY_DELAY_SECONDS", "").strip() or env.get("BANK_DELAY_SECONDS", "").strip()
    return float(raw) if raw else DEFAULT_DELAY_SECONDS


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def _maybe_fail(kv: Kv, run_id: str, invoice_id: str, env: Mapping[str, str]) -> None:
    spec = env.get("BANK_FAIL", "").strip()
    if not spec:
        return
    target, _, times = spec.partition(":")
    if target != invoice_id:
        return
    calls = await incr(kv, f"bankfail/{run_id}/{invoice_id}")
    if calls <= int(times or 1):
        raise BankError(f"sandbox bank unavailable (injected failure {calls}/{times or 1} for {invoice_id})")


def account_key(run_id: str, invoice_id: str) -> str:
    return f"bank/{run_id}/{invoice_id}"


def outbox_key(run_id: str, invoice_id: str) -> str:
    return f"outbox/{run_id}/{invoice_id}"


async def _send_once(kv: Kv, key: str, field: str, idem: str, item: dict, check: bool) -> tuple[dict, bool]:
    """Append `item` to the record's list in one versioned write; with `check`, a list that already
    holds `idem` is left alone and its original entry is returned (dedup_hit=True)."""
    found: dict = {}

    def change(record):
        record = record or {field: []}
        if check:
            for earlier in record[field]:
                if earlier["idempotency_key"] == idem:
                    found["entry"] = earlier
                    return record
        found.pop("entry", None)
        return {**record, field: [*record[field], item]}

    await update(kv, key, change, None)
    if "entry" in found:
        return found["entry"], True
    return item, False


def paid_key(invoice_id: str) -> str:
    """The bank's record of which batch pays an invoice, across all batches."""
    return f"paid/{invoice_id}"


async def paid_elsewhere(kv: Kv, invoice_id: str, run_id: str | None = None) -> dict | None:
    """{"batch_id", "confirmation"} when another batch than `run_id` holds this invoice's payment."""
    row = await kv.get(paid_key(invoice_id))
    if not row or row[0]["batch_id"] == run_id:
        return None
    owner = row[0]["batch_id"]
    sent = await transfers(kv, owner, invoice_id)
    return {"batch_id": owner, "confirmation": sent[0]["confirmation"] if sent else "payment in progress"}


async def _claim(kv: Kv, invoice_id: str, run_id: str) -> dict | None:
    """Claim the invoice for this batch (create-only). None when ours (first time or a re-run)."""
    try:
        await kv.put(paid_key(invoice_id), {"batch_id": run_id, "at": _now()}, if_match=0)
        return None
    except KvConflict:
        return await paid_elsewhere(kv, invoice_id, run_id)


async def pay(kv: Kv, run_id: str, invoice: dict, *, env: Mapping[str, str] | None = None) -> dict:
    """Pay one invoice. Returns the confirmation plus dedup_hit, or {"already_paid": {...}} when another
    batch paid (or is paying) this invoice: then nothing is sent."""
    env = os.environ if env is None else env
    check = exactly_once(env)
    idem = idempotency_key(run_id, invoice["id"])
    await _maybe_fail(kv, run_id, invoice["id"], env)
    if check:
        other = await _claim(kv, invoice["id"], run_id)
        if other is not None:
            return {"already_paid": other, "dedup_hit": False, "amount": invoice["amount"]}
    await asyncio.sleep(_delay(env))
    transfer = {"confirmation": f"SBX-PAY-{uuid.uuid4().hex[:10].upper()}", "idempotency_key": idem,
                "invoice": invoice["id"], "vendor": invoice["vendor"], "account": invoice["account"],
                "amount": invoice["amount"], "at": _now(), "boot": ledger.BOOT}
    entry, dedup = await _send_once(kv, account_key(run_id, invoice["id"]), "transfers", idem, transfer, check)
    return {**entry, "dedup_hit": dedup}


async def remit(kv: Kv, run_id: str, invoice: dict, confirmation: str, *,
                env: Mapping[str, str] | None = None) -> dict:
    """Queue the remittance email to the vendor (sandbox outbox). Returns the message plus dedup_hit."""
    env = os.environ if env is None else env
    idem = idempotency_key(run_id, invoice["id"])
    message = {"message_id": f"SBX-MAIL-{uuid.uuid4().hex[:10].upper()}", "idempotency_key": idem,
               "to": invoice["vendor"], "invoice": invoice["id"], "confirmation": confirmation,
               "body": (f"We paid invoice {invoice['number']} ({money(invoice['amount'])}), "
                        f"confirmation {confirmation}."),
               "at": _now(), "boot": ledger.BOOT}
    entry, dedup = await _send_once(kv, outbox_key(run_id, invoice["id"]), "emails", idem, message,
                                    exactly_once(env))
    return {**entry, "dedup_hit": dedup}


async def transfers(kv: Kv, run_id: str, invoice_id: str) -> list[dict]:
    row = await kv.get(account_key(run_id, invoice_id))
    return row[0]["transfers"] if row else []


async def emails(kv: Kv, run_id: str, invoice_id: str) -> list[dict]:
    row = await kv.get(outbox_key(run_id, invoice_id))
    return row[0]["emails"] if row else []


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"
