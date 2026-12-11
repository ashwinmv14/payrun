"""Terminate and purge one workflow instance in Catalyst, using the App ID token from .env
(coordinator by default, `--executor` for the executor's App ID). Prints status only, no secrets.

    .venv/bin/python scripts/end_workflow.py <instance-id> [--executor] [--check]
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(executor: bool) -> None:
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ[key.strip()] = value.strip().strip('"').strip("'")
    if executor:
        os.environ["DAPR_API_TOKEN"] = os.environ["EXECUTOR_DAPR_API_TOKEN"]
    os.environ.pop("EXECUTOR_DAPR_API_TOKEN", None)


def main() -> None:
    instance = sys.argv[1]
    load_env("--executor" in sys.argv)
    from dapr.ext.workflow import DaprWorkflowClient

    client = DaprWorkflowClient()
    state = client.get_workflow_state(instance, fetch_payloads=False)
    print("before:", state.runtime_status.name if state else "not found")
    if state is None or "--check" in sys.argv:
        return
    if state.runtime_status.name in ("RUNNING", "PENDING", "SUSPENDED"):
        client.terminate_workflow(instance)
        for _ in range(30):
            state = client.get_workflow_state(instance, fetch_payloads=False)
            if state and state.runtime_status.name == "TERMINATED":
                break
            time.sleep(1)
        print("after terminate:", state.runtime_status.name if state else "not found")
    client.purge_workflow(instance)
    state = client.get_workflow_state(instance, fetch_payloads=False)
    print("after purge:", state.runtime_status.name if state else "not found (purged)")


if __name__ == "__main__":
    main()
