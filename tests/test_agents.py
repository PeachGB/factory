from __future__ import annotations

import dataclasses
from importlib import resources
import json

import pytest

from factory_graph import agents as agents_module
from factory_graph import config as config_module


@pytest.fixture(scope="module")
def cfg(tmp_path_factory: pytest.TempPathFactory):
    base = tmp_path_factory.mktemp("factory-agents-config")
    env = {
        "HOME": str(base / "home"),
        "XDG_CONFIG_HOME": str(base / "config"),
        "XDG_STATE_HOME": str(base / "state"),
    }
    return config_module.load(None, env)


@pytest.fixture(scope="module")
def builtin(cfg):
    return agents_module.builtin_agents(cfg)


EXPECTED_IDS = {
    "lead", "product", "architect", "design", "build", "qa", "security",
    "release", "review", "researcher", "resolver", "merge-tester",
    "merge-reviewer", "chat", "intake", "splitter", "planner",
}

EXPECTED_NAMES = {
    "lead": "Lead",
    "product": "Product",
    "architect": "Architect",
    "design": "Design",
    "build": "Builder",
    "qa": "QA",
    "security": "Security",
    "release": "Release",
    "review": "Reviewer",
    "researcher": "Research",
    "resolver": "Conflict Resolver",
    "merge-tester": "Merge Tester",
    "merge-reviewer": "Merge Reviewer",
    "chat": "Chat",
    "intake": "Intake",
    "splitter": "Splitter",
    "planner": "Planner",
}

def test_cards_have_role_names_and_descriptions() -> None:
    cards = json.loads(
        resources.files("factory_graph")
        .joinpath("builtin", "agents.json")
        .read_text(encoding="utf-8")
    )
    assert {card["id"] for card in cards} == EXPECTED_IDS
    assert len(cards) == len(EXPECTED_IDS)
    for card in cards:
        assert set(card) == {"id", "name", "description", "role"}
        assert card["name"].strip()
        assert 0 < len(card["description"]) <= 120
    names = [card["name"] for card in cards]
    descriptions = [card["description"] for card in cards]
    assert len(set(names)) == len(names)
    assert len(set(descriptions)) == len(descriptions)

    by_id = {card["id"]: card for card in cards}
    for agent_id, name in EXPECTED_NAMES.items():
        assert by_id[agent_id]["name"] == name


def test_legacy_agent_fields_still_load() -> None:
    legacy = {
        "schema": 1, "id": "custom", "name": "Custom", "role": "build",
        "look": {"head": "round", "hair": "short", "gear": "none", "shirt": "plain",
                 "face": "smile", "skin": 0, "hairColor": 0, "colorA": 0, "colorB": 1},
        "personality": "Arregla lo que falla.",
        "prompt": None, "models": ["opencode-go/model-a"], "escalation": [],
        "escalate_after": 2, "effort": None, "access": "write",
        "timeout_s": 3600, "max_turns": 150, "skills": [],
    }
    doc = agents_module.AgentDoc.model_validate(legacy)
    assert doc.description == "Arregla lo que falla."
    assert not hasattr(doc, "look")
    assert "look" not in doc.model_dump() and "personality" not in doc.model_dump()
    both = {**legacy, "description": "La nueva descripción."}
    assert agents_module.AgentDoc.model_validate(both).description == "La nueva descripción."


def test_builtin_agents_take_role_config_fields(cfg, builtin) -> None:
    assert set(builtin) == EXPECTED_IDS
    expected_roles = {
        "lead": "lead", "product": "product", "architect": "architect",
        "design": "design", "build": "build", "qa": "qa",
        "security": "security", "release": "release", "review": "review",
        "researcher": "architect", "resolver": "build",
        "merge-tester": "qa", "merge-reviewer": "review",
        "chat": "chat", "intake": "intake", "splitter": "splitter", "planner": "splitter",
    }
    for agent_id, agent in builtin.items():
        assert agent.id == agent_id
        assert agent.role == expected_roles[agent_id]
        role_config = cfg.roles.get(agent.role) or cfg.roles["product"]
        escalation = getattr(role_config, "escalation", None) or ()
        assert agent.models == [str(model) for model in role_config.models]
        assert agent.escalation == [str(model) for model in escalation]
        assert agent.escalate_after == getattr(role_config, "escalate_after", 2)
        assert agent.effort == role_config.effort
        assert agent.access == role_config.access.value
        assert agent.timeout_s == role_config.timeout_s
        assert agent.max_turns == role_config.max_turns
        own = agent.id in ("researcher", "resolver", "merge-tester", "merge-reviewer", "planner")
        assert (agent.prompt is not None) == own
        assert agent.skills == []


def test_missing_chat_and_intake_roles_fall_back_to_product(cfg) -> None:
    roles = {
        role: value
        for role, value in cfg.roles.items()
        if role not in ("chat", "intake")
    }
    reduced = dataclasses.replace(cfg, roles=roles)
    ago = agents_module.builtin_agents(reduced)
    product = roles["product"]
    for agent_id in ("chat", "intake"):
        agent = ago[agent_id]
        assert agent.models == [str(model) for model in product.models]
        assert agent.escalation == [
            str(model) for model in (getattr(product, "escalation", None) or ())
        ]
        assert agent.escalate_after == getattr(product, "escalate_after", 2)
        assert agent.effort == product.effort
        assert agent.access == product.access.value
        assert agent.timeout_s == product.timeout_s
        assert agent.max_turns == product.max_turns


def test_validate_agent_errors_and_warning(builtin) -> None:
    for agent in builtin.values():
        issues = agents_module.validate_agent(agent)
        assert not [issue for issue in issues if issue.severity == "error"], agent.id

    product = builtin["product"]
    above = product.model_copy(update={"access": "write"})
    errors = [
        issue for issue in agents_module.validate_agent(above)
        if issue.severity == "error"
    ]
    assert {issue.code for issue in errors} == {"A1"}

    bad_model = product.model_copy(update={"models": ["missing-slash"]})
    errors = [
        issue for issue in agents_module.validate_agent(bad_model)
        if issue.severity == "error"
    ]
    assert {issue.code for issue in errors} == {"A2"}

    bad_escalation = product.model_copy(update={"escalation": ["also-bad"]})
    errors = [
        issue for issue in agents_module.validate_agent(bad_escalation)
        if issue.severity == "error"
    ]
    assert {issue.code for issue in errors} == {"A2"}

    single = product.model_copy(update={"models": ["opencode-go/glm-5.3"]})
    warnings = [
        issue for issue in agents_module.validate_agent(single)
        if issue.severity == "warning"
    ]
    assert {issue.code for issue in warnings} == {"W1"}


def test_legacy_default_names_and_football_descriptions_migrate_for_builtins() -> None:
    from factory_graph.api.schema import LEGACY_BUILTIN_AGENTS
    cards = json.loads(
        resources.files("factory_graph")
        .joinpath("builtin", "agents.json")
        .read_text(encoding="utf-8")
    )
    by_id = {card["id"]: card for card in cards}
    for agent_id, legacy in LEGACY_BUILTIN_AGENTS.items():
        assert legacy["name"] == by_id[agent_id]["name"]
        assert legacy["description"] == by_id[agent_id]["description"]
        old = {
            "schema": 1, "id": agent_id, "name": legacy["old_name"], "role": by_id[agent_id]["role"],
            "look": {"head": "round"}, "personality": legacy["old_description"],
            "prompt": None, "models": ["opencode-go/model-a"], "escalation": [],
            "escalate_after": 2, "effort": None, "access": "read",
            "timeout_s": 3600, "max_turns": 150, "skills": [],
        }
        doc = agents_module.AgentDoc.model_validate(old)
        assert doc.name == legacy["name"]
        assert doc.description == legacy["description"]
    custom = {"schema": 1, "id": "build", "name": "Tano Custom", "role": "build",
              "description": "My own description.", "prompt": None, "models": ["opencode-go/model-a"],
              "escalation": [], "escalate_after": 2, "effort": None, "access": "write",
              "timeout_s": 3600, "max_turns": 150, "skills": []}
    got = agents_module.AgentDoc.model_validate(custom)
    assert got.name == "Tano Custom" and got.description == "My own description."

def test_splitter_builtin_agent_loads_with_role_config(cfg, builtin) -> None:
    agent = builtin["splitter"]
    assert agent.id == "splitter"
    assert agent.name == "Splitter"
    assert agent.description == "Parte un ticket demasiado grande en subtickets que se sostienen solos."
    assert agent.role == "splitter"
    assert agent.access == "read"
    assert agent.models == ["claude-code/opus", "opencode-go/glm-5.3"]
    assert agent.effort == "high"
    assert agent.max_turns == 300
    assert agent.timeout_s == 7200
    assert agent.prompt is None
    assert not [issue for issue in agents_module.validate_agent(agent) if issue.severity == "error"]
