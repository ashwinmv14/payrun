"""Set one agent's Catalyst secrets on Nasiko from .env, never printing a value.

    .venv/bin/python scripts/set_secrets.py coordinator <agent-name>
    .venv/bin/python scripts/set_secrets.py executor <agent-name>

coordinator: DAPR_HTTP_ENDPOINT, DAPR_GRPC_ENDPOINT, DAPR_API_TOKEN (App ID payrun-agent)
executor:    the same endpoints, DAPR_API_TOKEN = EXECUTOR_DAPR_API_TOKEN (App ID payrun-executor)
Extra KEY=VALUE arguments (non-secret settings such as EXECUTOR_URL) are set the same way.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def main(role: str, agent: str, extra: list[str]) -> None:
    env = read_env()
    values = {"DAPR_HTTP_ENDPOINT": env["DAPR_HTTP_ENDPOINT"], "DAPR_GRPC_ENDPOINT": env["DAPR_GRPC_ENDPOINT"],
              "DAPR_API_TOKEN": env["EXECUTOR_DAPR_API_TOKEN"] if role == "executor" else env["DAPR_API_TOKEN"]}
    for item in extra:
        key, value = item.split("=", 1)
        values[key] = value
    secrets = [v for v in values.values() if v]
    for key, value in values.items():
        result = subprocess.run(["nasiko", "secrets", "set", key, value, "--agent", agent],
                                capture_output=True, text=True)
        output = (result.stdout + result.stderr).strip()
        for s in secrets:
            output = output.replace(s, "***")
        print(f"{key}: exit {result.returncode} {output[:160]}")
        if result.returncode != 0:
            sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("coordinator", "executor"):
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
