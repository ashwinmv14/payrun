"""Prompts, the propose template and fixed replies. Every number in a reply is computed here from
the run's own data; the LLM (when configured) only rewords facts it is given."""

from __future__ import annotations

from bank import money

PROPOSE_SYSTEM = (
    "You are an accounts-payable assistant. Below are the facts of this week's payment run. Write a "
    "summary of at most 80 words for the AP lead: how many invoices will be paid and the total, and "
    "each held invoice with its reason. Use only the numbers given; do not add any."
)

APPROVE, CANCEL = "approve", "cancel"

STILL_FINISHING = ("Your payment run is still finishing after a restart. Send any message in a minute "
                   "and I'll deliver its result.")
LOST_RUN = ("Your payment run was interrupted and could not be resumed. Nothing more will be paid by it; "
            "check the ledger before starting a new run.")
RECOVERED_NOTE = "_Recovered after a restart: this is the result of your earlier message._\n\n"
NOT_A_CHOICE = "Reply **approve** to pay these invoices, or **cancel**."
CANCELLED = "Cancelled. No invoice was paid."


def held_lines(invoices: list[dict], holds: dict[str, list[str]]) -> list[str]:
    by_id = {i["id"]: i for i in invoices}
    return [f"- **{iid}** {by_id[iid]['vendor']} {money(by_id[iid]['amount'])}: {'; '.join(reasons)}"
            for iid, reasons in sorted(holds.items())]


def run_facts(invoices: list[dict], to_pay: list[str], holds: dict[str, list[str]]) -> str:
    """The template summary; also the facts the LLM is given."""
    total = sum(i["amount"] for i in invoices if i["id"] in to_pay)
    return "\n".join([f"**Payment run:** {len(to_pay)} of {len(invoices)} approved, due invoices to pay, "
                      f"{money(total)} in total.",
                      f"**Held ({len(holds)}), not paid:**", *held_lines(invoices, holds)])


def question_header(to_pay: int, total_cents: int) -> str:
    return f"Approve paying {to_pay} invoices ({money(total_cents)})?"


def counts_line(report: dict, holds: dict[str, list[str]]) -> str:
    reasons = "; ".join(f"{iid} {', '.join(r)}" for iid, r in sorted(holds.items()))
    line = (f"{len(report['paid_once'])} paid once, {len(report['skipped'])} skipped, "
            f"{len(report['held_untouched'])} held: {reasons}")
    if report.get("held_already_paid"):
        line += (f". HELD, ALREADY PAID IN ANOTHER BATCH (executor): {len(report['held_already_paid'])}: "
                 f"{', '.join(report['held_already_paid'])}")
    if report["duplicated"]:
        line += (f". DUPLICATED: {', '.join(report['duplicated'])} "
                 f"({money(report['duplicated_cents'])} paid twice)")
    if report["failed"]:
        line += f". FAILED: {', '.join(report['failed'])}"
    if report["held_but_paid"]:
        line += f". HELD BUT PAID: {', '.join(report['held_but_paid'])}"
    return line


def recovered_note(resumed) -> str:
    """The line before a reply that a restarted process finished. `resumed` is ledger.Resumed or None."""
    if resumed is None:
        return RECOVERED_NOTE
    crashed_in = resumed.after[0]
    kept = (f"{len(resumed.before)} step(s) had finished on the old process (`{resumed.old_process}`) and "
            f"were not run again; **{crashed_in}** onwards ran") if resumed.before else "every step ran"
    return (f"_↻ The agent's process restarted during **{crashed_in}**. Diagrid resumed the same workflow "
            f"from its saved state: {kept} on the new process (`{resumed.new_process}`)._\n\n")
