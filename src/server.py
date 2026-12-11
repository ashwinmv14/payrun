"""PayRun's A2A server, for either agent (PAYRUN_ROLE = coordinator | executor):

- coordinator: select, check in a Relate graph, propose + approval, handoff to the executor, reconcile.
- executor: accepts a batch once per batch_id, pays each invoice once, remits, reports.

Durable through Diagrid Catalyst when configured (each agent with its own App ID). Built on
brief-graph-diagrid. Entry points: coordinator_main.py, executor_main.py (and __main__.py, which
reads PAYRUN_ROLE). Nothing here calls a model or the state store at startup.
"""

import logging
import os

logging.basicConfig(level=logging.INFO)

# Telemetry must initialize before a2a-sdk and Starlette are imported.
from telemetry import TraceparentMiddleware, init_telemetry

ROLE = os.environ.get("PAYRUN_ROLE", "coordinator").strip().lower()
if ROLE not in ("coordinator", "executor"):
    raise SystemExit(f"PAYRUN_ROLE must be coordinator or executor, not {ROLE!r}")
init_telemetry(os.environ.get("OTEL_SERVICE_NAME", f"payrun-{ROLE}"))

import click
import uvicorn
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentSkill,
)
from openai import AsyncOpenAI
from starlette.applications import Starlette

import card
import durable
from agent_executor import PayRunExecutor
from batch import BatchAgent
from graph import PayRunAgent
from nasiko_state import install_shutdown_hooks, make_task_store
from request_handler import PayRunRequestHandler
from store import Kv, kv_from_env

logger = logging.getLogger(__name__)

DEFAULT_BIND_PORT = 8000
WORKFLOW_NAMES = {"coordinator": "payrun", "executor": "payrun-executor"}
DEFAULT_MODEL = "gpt-4o-mini"


def build_agent_card(host: str, port: int) -> AgentCard:
    return AgentCard(
        name=card.ROLES[ROLE]["name"],
        description=card.ROLES[ROLE]["description"],
        supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=f"http://{host}:{port}/")],
        version=card.AGENT_VERSION,
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        capabilities=AgentCapabilities(
            streaming=True,  # the server recovers a cut reply only from an open stream
            extensions=[AgentExtension(uri=card.RESUMABLE_EXTENSION_URI,
                                       description=card.RESUMABLE_EXTENSION_DESCRIPTION, required=False)],
        ),
        skills=[AgentSkill(id=card.ROLES[ROLE]["skill_id"], name=card.ROLES[ROLE]["skill_name"], description=card.ROLES[ROLE]["skill_description"],
                           tags=card.ROLES[ROLE]["tags"], examples=card.ROLES[ROLE]["examples"])],
    )


def build_app(executor: PayRunExecutor, agent: PayRunAgent, kv: Kv, host: str, port: int):
    agent_card = build_agent_card(host, port)
    handler = PayRunRequestHandler(agent_executor=executor, task_store=make_task_store(), agent_card=agent_card,
                                  agent=agent, kv=kv)
    app = Starlette(routes=create_agent_card_routes(agent_card) + create_jsonrpc_routes(handler, rpc_url="/"))
    install_shutdown_hooks(app)
    return TraceparentMiddleware(app)


def make_clients() -> tuple[AsyncOpenAI | None, Kv]:
    """Fresh LLM and state-store clients from the platform's environment: the LLM router
    (OPENAI_BASE_URL / OPENAI_API_KEY) and the agent-state store (NASIKO_STATE_URL /
    NASIKO_AGENT_TOKEN). No OPENAI_API_KEY means no LLM: `propose` uses its template.
    Neither client calls out on creation."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    llm = AsyncOpenAI(api_key=key, base_url=os.environ.get("OPENAI_BASE_URL") or None) if key else None
    return llm, kv_from_env()


def build_agent() -> PayRunAgent:
    agent_class = BatchAgent if ROLE == "executor" else PayRunAgent
    if not durable.catalyst_requested():
        logger.info("in-process mode: no Diagrid Catalyst settings found")
        return agent_class()
    missing = durable.missing_settings()
    if missing:
        logger.error("Catalyst settings incomplete, missing %s: running in process", ", ".join(missing))
        return agent_class()
    name = WORKFLOW_NAMES[ROLE]
    return agent_class(clients=make_clients, durable=lambda graph: durable.CatalystRunner(graph, name=name))


@click.command()
@click.option("--host", default="0.0.0.0")
@click.option("--port", default=DEFAULT_BIND_PORT, type=int)
def main(host: str, port: int) -> None:
    llm, kv = make_clients()
    model = os.environ.get("OPENAI_MODEL") or os.environ.get("MODEL") or DEFAULT_MODEL
    if llm is None:
        logger.info("no OPENAI_API_KEY: propose uses its template summary")
    agent = build_agent()
    if ROLE == "coordinator":
        import threading

        import handoff
        logger.info("executor route: %s", handoff.executor_url().split("?")[0])
        threading.Thread(target=handoff.probe, daemon=True).start()
    executor = PayRunExecutor(agent, llm, model, kv)
    logger.info("payrun %s listening on %s:%s (exactly-once %s)", ROLE, host, port,
                os.environ.get("EXACTLY_ONCE", "on"))
    try:
        uvicorn.run(build_app(executor, agent, kv, host, port), host=host, port=port)
    finally:
        agent.close()


if __name__ == "__main__":
    main()
