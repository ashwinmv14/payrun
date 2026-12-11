"""Card text for both PayRun agents, shared by server.py (the served card) and the AgentCard.json
files (AgentCard.json = coordinator, executor/AgentCard.json = executor; scripts/write_cards.py
writes them, a test checks them)."""

AGENT_VERSION = "0.2.0"

ROLES = {
    "coordinator": {
        "name": "payrun-coordinator",
        "description": (
            "Coordinates a durable accounts-payable payment run so every invoice is paid exactly once, even "
            "when an agent is killed mid-run. It selects this week's approved, due invoices, checks each in a "
            "Relate (Neo4j) graph for duplicates, shared vendor bank accounts and invoices already in another "
            "batch, holds the flagged ones and asks you to approve. Then it hands the batch to the "
            "payrun-executor agent over A2A with a handoff key (its Diagrid Catalyst workflow instance id), "
            "waits for the executor's bank statement and reconciles paid vs approved. The reply ends with "
            "both agents' ledgers: each step, which pod ran it, the attempt, and whether a re-run was a dedup "
            "hit. Synthetic data; the bank and outbox are sandboxes."
        ),
        "skill_id": "payment-run",
        "skill_name": "Payment run",
        "skill_description": (
            "Prepare this week's payment run: select approved, due invoices, check them in a Relate graph, "
            "hold flagged ones with reasons, ask for approval, hand the batch to the executor, reconcile."
        ),
        "tags": ["accounts payable", "payments", "exactly once", "multi-agent", "a2a", "relate", "neo4j",
                 "durable", "diagrid"],
        "examples": ["Prepare this week's payment run", "approve", "cancel"],
    },
    "executor": {
        "name": "payrun-executor",
        "description": (
            "Executes payment batches for payrun-coordinator. Accepts each batch once per batch id (a repeat "
            "returns the existing batch's status), pays each invoice as its own Diagrid Catalyst workflow "
            "activity against a sandbox bank with idempotency key batch id + invoice id, sends remittances to "
            "a sandbox outbox and reports a bank statement back. Called by the coordinator, not by people."
        ),
        "skill_id": "execute-payment-batch",
        "skill_name": "Execute payment batch",
        "skill_description": (
            "Input: a payrun.batch JSON message (batch_id, coordinator_instance_id, invoices). Output: the "
            "batch status JSON; when done, the bank statement and the executor's ledger."
        ),
        "tags": ["accounts payable", "payments", "exactly once", "idempotency", "a2a", "durable", "diagrid"],
        "examples": ['{"type": "payrun.batch", "batch_id": "...", "coordinator_instance_id": "...", "invoices": []}'],
    },
}

CARD_FILES = {"coordinator": "AgentCard.json", "executor": "executor/AgentCard.json"}

# Opt-in for the platform: when this agent's reply stream is cut by a restart, it asks for the task
# with GetTask and replays the finished result instead of reporting the connection lost.
RESUMABLE_EXTENSION_URI = "urn:nasiko:a2a:resumable-tasks:v1"
RESUMABLE_EXTENSION_DESCRIPTION = "Finishes a task interrupted by a restart when asked with GetTask"
