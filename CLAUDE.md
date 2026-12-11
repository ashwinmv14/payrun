# PayRun: rules for this repo

Hackathon build, Dec 11. **Submission deadline 4:00 PM PST; stop building at 3:00 PM.** Full plan: CRASHTEST_PLAN.md (read it first).

## What we're building
A durable payment-run agent (accounts payable): select invoices -> check them in a Relate graph -> human approval -> pay each invoice once -> remittance -> reconcile. Base: fork of github.com/nasiko-ankit/brief-graph-diagrid (Python, A2A port 8000, LangGraph, Diagrid Catalyst durable mode, Nasiko state store, Relate, OTel, CRASH_AT_STEP). Credit it in the README.

## How we work
- One block at a time (the user pastes each). Report after each block, then stop and wait.
- Reuse the base repo's patterns (durable.py, nasiko_state.py, graphdb.py, telemetry). Simplest thing that works; no refactors.
- Run the base repo before changing it.
- Never invent numbers; every number in README/replies comes from a saved run in runs/.
- Report honestly: what failed, what wasn't tested.

## Facts that matter
- Activities are at-least-once: a step in flight when the pod dies re-runs. Every side effect (bank payment, outbox) uses idempotency key = Diagrid instance ID + invoice ID and checks before writing.
- State that must survive the pod lives in Diagrid Catalyst (workflow) and the Nasiko state store (bank ledger, outbox, job). Nothing important in local files inside the container. The Relate graph is read-only seed data in the image.
- Earlier local test (Claude Agents runner): the history doesn't show a re-run, and the runner recorded a failed call as completed. So our own ledger/spans are the evidence; errors must raise, not be swallowed.
- Use one Catalyst App ID for this agent only.

## Safety
- No keys/tokens in code, logs, commits, screenshots or chat. .env is gitignored. Deployed agent uses Nasiko's injected LLM settings.
- Synthetic data only; the "bank" and outbox are sandboxes.
- Kill only processes/pods of this project.
- Tone: Diagrid makes the run finish; our keys make each payment happen once. Never "Diagrid is broken".
