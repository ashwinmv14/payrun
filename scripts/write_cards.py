"""Write AgentCard.json (coordinator) and executor/AgentCard.json from src/card.py."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import card  # noqa: E402

for role, path in card.CARD_FILES.items():
    r = card.ROLES[role]
    doc = {
        "protocolVersion": "0.2.9", "name": r["name"], "description": r["description"],
        "url": "http://localhost:8000/", "agentFramework": "langgraph", "preferredTransport": "JSONRPC",
        "provider": {"organization": "PayRun (built on Nasiko's brief-graph-diagrid)",
                     "url": "https://github.com/nasiko-ankit/brief-graph-diagrid"},
        "version": card.AGENT_VERSION,
        "capabilities": {"streaming": True, "pushNotifications": False, "stateTransitionHistory": False,
                         "chat_agent": role == "coordinator",
                         "extensions": [{"uri": card.RESUMABLE_EXTENSION_URI,
                                         "description": card.RESUMABLE_EXTENSION_DESCRIPTION, "required": False}]},
        "securitySchemes": {}, "security": [],
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": r["skill_id"], "name": r["skill_name"], "description": r["skill_description"],
                    "tags": r["tags"], "examples": r["examples"], "inputModes": ["text/plain"],
                    "outputModes": ["text/plain"]}],
        "supportsAuthenticatedExtendedCard": False,
    }
    out = ROOT / path
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(doc, indent=2) + "\n")
    print("wrote", path)
