"""Built-in agent cards and pure validation of agent documents."""
from __future__ import annotations

import json
import re
from importlib import resources
from typing import Any

from . import config as config_module
from . import contracts as contracts_module
from .api.schema import MODEL_REF_PATTERN, AgentDoc, Issue
from .contracts import Access

# The map lives in config.py today and may move to contracts.py later.
ROLE_DEFAULT_ACCESS = getattr(
    contracts_module, "ROLE_DEFAULT_ACCESS", None
) or config_module.ROLE_DEFAULT_ACCESS
_DEFAULT_ACCESS: dict[str, Access] = {
    role: access for role, access in ROLE_DEFAULT_ACCESS.items()
}
_DEFAULT_ACCESS.setdefault("chat", Access.READ)
_DEFAULT_ACCESS.setdefault("intake", Access.READ)

_ACCESS_RANK = {Access.READ: 0, Access.VERIFY: 1, Access.WRITE: 2}
_MODEL_REF = re.compile(MODEL_REF_PATTERN)


def _agent_issue(
    path: str,
    code: str,
    message: str,
    *,
    severity: str = "error",
) -> Issue:
    return Issue(path=path, code=code, message=message, severity=severity)


def _model_refs(value: tuple[Any, ...] | list[Any]) -> list[str]:
    return [str(model) for model in value or ()]


def _own_prompt(agent_id: str, role: str) -> str | None:
    """prompts/<agent id>.md, for the built-in agents that do something else than their base role."""
    path = resources.files("factory_graph").joinpath("prompts", f"{agent_id}.md")
    return path.read_text(encoding="utf-8") if agent_id != role and path.is_file() else None


def builtin_agents(config: Any) -> dict[str, AgentDoc]:
    """Build the built-in agents from the JSON cards and the role config."""
    cards = json.loads(
        resources.files("factory_graph")
        .joinpath("builtin", "agents.json")
        .read_text(encoding="utf-8")
    )
    result: dict[str, AgentDoc] = {}
    for card in cards:
        role = str(card["role"])
        role_config = config.roles.get(role) or config.roles["product"]
        escalation = getattr(role_config, "escalation", None) or ()
        access = role_config.access
        agent = AgentDoc(
            schema=1,
            id=card["id"],
            name=card["name"],
            look=card["look"],
            personality=card["personality"],
            role=role,
            prompt=_own_prompt(card["id"], role),
            models=_model_refs(role_config.models),
            escalation=_model_refs(escalation),
            escalate_after=int(getattr(role_config, "escalate_after", 2)),
            effort=role_config.effort,
            access=access.value if isinstance(access, Access) else str(access),
            timeout_s=int(role_config.timeout_s),
            max_turns=int(role_config.max_turns),
            skills=[],
        )
        result[agent.id] = agent
    return result


def validate_agent(doc: AgentDoc) -> list[Issue]:
    """Return the blocking errors and warnings of one agent document."""
    issues: list[Issue] = []
    default_access = _DEFAULT_ACCESS.get(doc.role, Access.READ)
    current_access = Access(doc.access)
    if _ACCESS_RANK[current_access] > _ACCESS_RANK[default_access]:
        issues.append(
            _agent_issue(
                "access",
                "A1",
                f"El acceso '{doc.access}' supera el del rol {doc.role}.",
            )
        )
    for field_name in ("models", "escalation"):
        refs = getattr(doc, field_name)
        for index, ref in enumerate(refs):
            if not isinstance(ref, str) or not _MODEL_REF.fullmatch(ref):
                issues.append(
                    _agent_issue(
                        f"{field_name}[{index}]",
                        "A2",
                        "El modelo tiene que tener la forma proveedor/modelo.",
                    )
                )
    if len(doc.models) == 1:
        issues.append(
            _agent_issue(
                "models",
                "W1",
                "Tiene un solo modelo, sin respaldo.",
                severity="warning",
            )
        )
    return issues
