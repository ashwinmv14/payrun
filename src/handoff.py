"""Coordinator → executor handoff over A2A (JSON-RPC SendMessage, non-streaming).

The batch is one text part holding JSON: {"type": "payrun.batch", "batch_id", "coordinator_instance_id",
"invoices": [...]}. The handoff key is batch_id = the coordinator's Diagrid instance id, which stays
the same when Catalyst re-runs the handoff activity on a new pod. Sending the same batch again is
safe: the executor accepts a batch_id once (state store, If-Match 0) and answers every repeat with
that batch's current status, so the coordinator polls by re-sending the same message.

The request carries the current span's traceparent, so the executor's spans join the same trace.
"""

from __future__ import annotations

import json
import os
import uuid

import httpx
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from nasiko_trace import suppressed_http_instrumentation

DEFAULT_URL = "http://localhost:8001/"
TIMEOUT_SECONDS = 30.0
BATCH_TYPE = "payrun.batch"


class HandoffError(Exception):
    """The executor could not be reached or answered with something other than a batch status."""


def executor_url() -> str:
    return os.environ.get("EXECUTOR_URL", "").strip() or DEFAULT_URL


def current_traceparent() -> str | None:
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


async def send(payload: dict, *, url: str | None = None, traceparent: str | None = None) -> dict:
    """Send the batch; returns the executor's status JSON. Raises HandoffError."""
    headers = {"A2A-Version": "1.0"}
    tp = traceparent or current_traceparent()
    if tp:
        headers["traceparent"] = tp
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendMessage",
            "params": {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER",
                                   "contextId": payload["batch_id"],
                                   "parts": [{"text": json.dumps(payload)}]}}}
    try:
        # keep our traceparent: httpx auto-instrumentation would replace it (nasiko_trace.py)
        with suppressed_http_instrumentation():
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as http:
                response = await http.post(url or executor_url(), json=body, headers=headers)
        response.raise_for_status()
        result = response.json()["result"]["task"]
        text = result["status"]["message"]["parts"][0]["text"]
        status = json.loads(text)
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
        raise HandoffError(f"executor handoff failed: {type(e).__name__}: {str(e)[:200]}") from e
    if status.get("batch_id") != payload["batch_id"]:
        raise HandoffError(f"executor answered for another batch: {str(status)[:200]}")
    return status
