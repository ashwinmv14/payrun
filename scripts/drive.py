"""Drive one PayRun job over A2A against a running agent and save the transcript to runs/.

    .venv/bin/python scripts/drive.py --label inprocess [--url http://localhost:8000/]

Sends "Prepare this week's payment run", then "approve". If the approve call is cut (the agent
process died, e.g. CRASH_AT), it keeps sending "status" in the same conversation until the agent
delivers the result Catalyst finished on the restarted process. Every reply is saved verbatim with
timings in runs/<utc timestamp>-<label>.json.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TRACEPARENT = "00-{}-{}-01"


def send(url: str, text: str, context_id: str, timeout: float) -> dict:
    tp = TRACEPARENT.format(uuid.uuid4().hex, uuid.uuid4().hex[:16])
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendMessage",
            "params": {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "contextId": context_id,
                                   "parts": [{"text": text}]}}}
    response = httpx.post(url, json=body, timeout=timeout,
                          headers={"A2A-Version": "1.0", "traceparent": tp})
    response.raise_for_status()
    task = response.json()["result"]["task"]
    return {"state": task["status"]["state"], "text": task["status"]["message"]["parts"][0]["text"]}


def wait_up(url: str, seconds: float) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if httpx.get(url.rstrip("/") + "/.well-known/agent-card.json", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise TimeoutError("agent did not come up")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--url", default="http://localhost:8000/")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    context_id = f"ctx-{uuid.uuid4().hex[:8]}"
    log: dict = {"label": args.label, "context_id": context_id, "started": datetime.now(UTC).isoformat(),
                 "settings": {k: os.environ.get(k, "") for k in ("COORDINATOR_CRASH_AT", "EXECUTOR_CRASH_AT", "EXACTLY_ONCE", "BANK_FAIL")},
                 "durable": os.environ.get("DURABLE") == "1", "turns": []}

    def turn(text: str) -> dict | None:
        t0 = time.time()
        try:
            reply = send(args.url, text, context_id, args.timeout)
        except (httpx.HTTPError, KeyError) as e:
            log["turns"].append({"sent": text, "error": f"{type(e).__name__}: {e}"[:300],
                                 "seconds": round(time.time() - t0, 2), "at": datetime.now(UTC).isoformat()})
            print(f">>> {text}\n<<< connection cut: {type(e).__name__}")
            return None
        log["turns"].append({"sent": text, **reply, "seconds": round(time.time() - t0, 2),
                             "at": datetime.now(UTC).isoformat()})
        print(f">>> {text}\n<<< [{reply['state']}] ({log['turns'][-1]['seconds']} s)\n{reply['text']}\n")
        return reply

    wait_up(args.url, 60)
    turn("Prepare this week's payment run")
    reply = turn("approve")
    cut_at = time.time()
    for _ in range(20):
        if reply is not None and reply["state"] == "TASK_STATE_COMPLETED" and "paid once" in reply["text"]:
            break
        if reply is not None and "could not be resumed" in reply["text"]:
            log["lost_run"] = True  # stop: another message would start a new job
            break
        wait_up(args.url, 120)
        reply = turn("status")
    if log["turns"][1].get("error"):
        log["recovery_seconds_from_cut_to_delivery"] = round(time.time() - cut_at, 2)
    log["finished"] = datetime.now(UTC).isoformat()
    out = ROOT / "runs" / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{args.label}.json"
    out.write_text(json.dumps(log, indent=2))
    print(f"saved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
