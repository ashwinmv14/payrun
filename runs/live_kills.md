# Live runs on Nasiko (free.app.nasiko.com), Dec 11

Status at 20:50 UTC: **both agents deployed in durable mode; happy path NOT finished; no live kill run yet.**

## Deployed

| Agent | Nasiko name | Agent ID | Version | Catalyst App ID | Mode (from its log) |
|---|---|---|---|---|---|
| coordinator | payrun-ashwinkumar | f96b60e2-48e8-46d2-a517-373c604b9150 | 0.2.4 | payrun-agent | "durable mode: each run is a Catalyst workflow (name 'payrun')" |
| executor | payrun-executor-ashwinkumar | d1747437-5f23-46a7-a4a3-879c51a42cb4 | 0.2.1 | payrun-executor | durable, worker connected to Catalyst |

- Packages: `scripts/package.sh <role>` → `dist/<role>/` (own AgentCard.json + Dockerfile at the top,
  `PAYRUN_ROLE` baked in, `.env.example` + `docker-compose.yml` declaring the setting names).
- Secrets: `scripts/set_secrets.py <role> <agent>` (`nasiko secrets set KEY VALUE --agent ...`, values
  read from .env, never printed).
- Executor route (coordinator 0.2.4): through Nasiko's agent proxy on the server's internal host,
  `http://10.24.0.15:8080/api/agents/d1747437-5f23-46a7-a4a3-879c51a42cb4/`, derived at start from
  NASIKO_STATE_URL + the `EXECUTOR_AGENT_ID` secret; `Authorization: Bearer $MCP_GATEWAY_TOKEN`
  (the coordinator's own gateway credential) + the turn's traceparent. See "Executor route" below.

## Found while deploying

1. Secrets set with `nasiko secrets set --agent` after the first upload were **not** in the container's
   environment after `nasiko restart` (logged "in-process mode: no Diagrid Catalyst settings found"),
   for both agents. They were present after a **new upload** (new version) made once the secrets
   existed, with the setting names declared in `.env.example`/`docker-compose.yml`. Which of the two
   (new upload vs. declared names) is required was not isolated.
2. `nasiko restart` creates a new deployment; `nasiko deployments ls` keeps listing older deployments
   of the same agent as "running" (`deployments get` reports 1 replica, the newest). Not yet checked
   which pod serves requests; the ledger's pod column will show it.
3. On Nasiko the LLM router is injected; `propose` called it and got `ValueError` (empty summary),
   so the template was used (as designed; reply says "template (LLM failed: ValueError)").
4. `nasiko chat` cannot answer the approve/cancel question without an interactive terminal
   ("this question needs an interactive terminal to answer"); sending "approve" as an argument
   re-shows the question instead of sending it.

## Executor route (21:00-21:10 UTC)

- First attempt, `EXECUTOR_URL` = the cluster DNS name from `nasiko ps -j`: the handoff failed with
  ConnectError "Name or service not known" (that name does not resolve from an agent pod).
- How Nasiko routes agent → agent (nasiko-src, server/src/auth/agent_caller.rs, agent_proxy.rs,
  agents/assistant-agent/main.py): `POST {server}/api/agents/{id}/`, Bearer = the calling agent's
  own `MCP_GATEWAY_TOKEN` (`ngt_` prefix), and the `traceparent` must name a live flow the caller
  takes part in (403 otherwise). `agent_acl`: no rows = no restriction. Peer calls are rate-limited
  per calling agent, default 300/min (our polling: ~30/min). The proxy may append org-context and
  time parts to the message; the executor reads only the first text part.
- Startup probe from inside the coordinator pod (no exec command in the CLI, so the coordinator logs
  it): `GET http://10.24.0.15:8080/api/agents/<executor>/.well-known/agent-card.json` →
  **HTTP 403 "traceparent does not resolve to a live flow"** with the gateway token present. So the
  host resolves, the route exists and the credential is accepted; only a live flow is missing, which
  a real turn provides. A full handoff through it has **not** run yet.
- Deleting the `EXECUTOR_URL` secret did not remove it from the next deployment's environment; it
  was cleared with `-e EXECUTOR_URL=` on upload (0.2.4).
- Open risks: (1) after a coordinator crash, its re-run handoff reuses the original traceparent; if
  Nasiko has closed that flow, the proxy will answer 403 and the handoff fails after its 10-min
  deadline. (2) The executor showed **parked** (scaled to zero) at 21:05; the proxy wakes a parked
  agent on a call, but Catalyst work for a parked executor waits until something wakes it.

## Happy path

- Run 1 ("Prepare this week's payment run"): **worked** — 17 of 20 to pay ($44,850.50), held INV-005
  (duplicate of paid INV-008), INV-011 (open batch BATCH-1201), INV-016 (shared bank account).
  Coordinator run `payrun-ses_6dea424692db4ebcbaf8a83c340242d8-3a15da9b`. Transcript:
  `runs/live/happy-1-prepare.txt`.
- Run 2 (approve → handoff → pay → reconcile): **not run** (blocked on finding 4).
- Spans in Nasiko Sessions / one trace across both agents: **not checked yet.**
- Catalyst dashboard: **not checked yet.**

## Live kills (a–d)

Not run yet. Planned record per kill: coordinator and executor instance IDs, invoice it resumed at,
reconcile metrics (handoff_send_attempts, handoff_send_failures, handoff_activity_runs,
executor_accept_repeats, batch_accepted_count, dedup_hits), payments per invoice, verdict.

## How to kill a pod on Nasiko (from `nasiko --help`, CLI 0.3.0)

- `nasiko restart <agent>`: replaces the container (new deployment). The process gets a normal
  shutdown (SIGTERM), not a hard kill.
- `nasiko stop <agent>` then `nasiko start <agent>`: same kind of stop, with a gap you control.
- No CLI command deletes a pod or sends SIGKILL. A hard, OOM-like exit is `CRASH_AT=<point>`
  (os._exit), which needs a new upload with `-e CRASH_AT=...` since restart does not apply new settings
  (finding 1). Whether organizers have a pod killer: ask staff.
