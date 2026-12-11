"""Coordinator → executor handoff over A2A (JSON-RPC SendMessage, non-streaming).

The batch is one text part holding JSON: {"type": "payrun.batch", "batch_id", "coordinator_instance_id",
"invoices": [...]}. The handoff key is batch_id = the coordinator's Diagrid instance id, which stays
the same when Catalyst re-runs the handoff activity on a new pod. Sending the same batch again is
safe: the executor accepts a batch_id once (state store, If-Match 0) and answers every repeat with
that batch's current status, so the coordinator polls by re-sending the same message.

The request carries the current span's traceparent, so the executor's spans join the same trace.

On Nasiko an agent reaches a peer through the platform's agent proxy, `{server}/api/agents/<id>/`
(nasiko-src server/src/auth/agent_caller.rs): Bearer = the caller's own MCP_GATEWAY_TOKEN, and the
traceparent must name a live flow the caller takes part in (the user's turn). The cluster DNS name
in `agents.url` does not resolve from an agent pod; the server's internal host does (it is the
NASIKO_STATE_URL host). So set EXECUTOR_AGENT_ID and the URL is derived from NASIKO_STATE_URL;
EXECUTOR_URL, when set, wins (local runs: http://localhost:8001/).
"""

from __future__ import annotations

import json
import logging
import os
import uuid

import httpx
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from nasiko_trace import suppressed_http_instrumentation

log = logging.getLogger("payrun.handoff")

DEFAULT_URL = "http://localhost:8001/"
STATE_SUFFIX = "/agent-state"
TIMEOUT_SECONDS = 30.0
BATCH_TYPE = "payrun.batch"


class HandoffError(Exception):
    """The executor could not be reached or answered with something other than a batch status."""


def executor_url(env=None) -> str:
    env = os.environ if env is None else env
    explicit = env.get("EXECUTOR_URL", "").strip()
    if explicit:
        return explicit
    agent_id = env.get("EXECUTOR_AGENT_ID", "").strip()
    state_url = env.get("NASIKO_STATE_URL", "").strip().rstrip("/")
    if agent_id and state_url.endswith(STATE_SUFFIX):
        return f"{state_url[: -len(STATE_SUFFIX)]}/agents/{agent_id}/"
    return DEFAULT_URL


def auth_headers(env=None) -> dict[str, str]:
    """The platform proxy authenticates a calling agent by its own gateway credential."""
    env = os.environ if env is None else env
    token = env.get("MCP_GATEWAY_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def probe() -> None:
    """Log whether the executor route answers from this pod (no secrets logged). Without a flow the
    proxy should refuse with 401/403: that still proves the name resolves and the route exists."""
    url = executor_url()
    try:
        response = httpx.get(url.rstrip("/") + "/.well-known/agent-card.json", headers=auth_headers(),
                             timeout=10)
        log.info("executor route probe: GET %s.well-known/agent-card.json -> HTTP %s %s (gateway token %s)",
                 url, response.status_code, response.text[:160].replace("\n", " "),
                 "present" if auth_headers() else "absent")
    except httpx.HTTPError as e:
        log.warning("executor route probe: %s unreachable: %s: %s", url, type(e).__name__, str(e)[:160])


def current_traceparent() -> str | None:
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


PAID_LOOKUP_TYPE = "payrun.paid_lookup"


async def lookup_paid(invoice_ids: list[str], *, url: str | None = None) -> dict:
    """Ask the executor which of these invoices any batch already paid: {invoice: {batch_id, confirmation}}.
    The bank is in the executor's state store, so the coordinator asks instead of reading it."""
    payload = {"type": PAID_LOOKUP_TYPE, "batch_id": f"lookup-{uuid.uuid4().hex[:8]}", "invoices": invoice_ids}
    status = await send(payload, url=url)
    return status.get("paid") or {}


async def send(payload: dict, *, url: str | None = None, traceparent: str | None = None) -> dict:
    """Send the batch; returns the executor's status JSON. Raises HandoffError."""
    headers = {"A2A-Version": "1.0", **auth_headers()}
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
