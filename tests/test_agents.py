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
    "merge-reviewer", "chat", "intake",
}

EXPECTED_CARDS = {
    "lead": (
        "Rosario",
        "Reparte el juego y no se guarda ninguna duda.",
        {"head": "round", "hair": "short", "gear": "headset", "shirt": "sash", "face": "smile", "skin": 1, "hairColor": 0, "colorA": 9, "colorB": 6},
    ),
    "architect": (
        "Vera",
        None,
        {"head": "long", "hair": "bun", "gear": "pencil", "shirt": "halves", "face": "calm", "skin": 0, "hairColor": 5, "colorA": 4, "colorB": 9},
    ),
    "build": (
        "Tano",
        None,
        {"head": "square", "hair": "short", "gear": "helmet", "shirt": "stripes", "face": "moustache", "skin": 2, "hairColor": 1, "colorA": 5, "colorB": 9},
    ),
    "qa": (
        "Mili",
        None,
        {"head": "round", "hair": "curly", "gear": "goggles", "shirt": "band", "face": "smile", "skin": 3, "hairColor": 0, "colorA": 3, "colorB": 2},
    ),
    "security": (
        "Bruno",
        None,
        {"head": "square", "hair": "none", "gear": "visor", "shirt": "plain", "face": "stern", "skin": 4, "hairColor": 0, "colorA": 11, "colorB": 1},
    ),
    "review": (
        "Elsa",
        None,
        {"head": "long", "hair": "parted", "gear": "loupe", "shirt": "hoops", "face": "stern", "skin": 1, "hairColor": 4, "colorA": 7, "colorB": 9},
    ),
    "product": (
        "Lucho",
        None,
        {"head": "round", "hair": "long", "gear": "glasses", "shirt": "plain", "face": "smile", "skin": 2, "hairColor": 2, "colorA": 1, "colorB": 9},
    ),
    "design": (
        "Abril",
        None,
        {"head": "long", "hair": "long", "gear": "beret", "shirt": "stripes", "face": "calm", "skin": 0, "hairColor": 3, "colorA": 0, "colorB": 9},
    ),
    "release": (
        "Quique",
        None,
        {"head": "round", "hair": "curly", "gear": "cap", "shirt": "band", "face": "beard", "skin": 1, "hairColor": 1, "colorA": 6, "colorB": 2},
    ),
}


def test_cards_have_names_looks_and_personalities() -> None:
    cards = json.loads(
        resources.files("factory_graph")
        .joinpath("builtin", "agents.json")
        .read_text(encoding="utf-8")
    )
    assert {card["id"] for card in cards} == EXPECTED_IDS
    assert len(cards) == len(EXPECTED_IDS)
    for card in cards:
        assert set(card) == {"id", "name", "look", "personality", "role"}
        assert card["name"].strip()
        assert 0 < len(card["personality"]) <= 120
        assert card["look"]
    names = [card["name"] for card in cards]
    personalities = [card["personality"] for card in cards]
    assert len(set(names)) == len(names)
    assert len(set(personalities)) == len(personalities)
    looks = [json.dumps(card["look"], sort_keys=True) for card in cards]
    assert len(set(looks)) == len(looks)

    by_id = {card["id"]: card for card in cards}
    for agent_id, (name, personality, look) in EXPECTED_CARDS.items():
        assert by_id[agent_id]["name"] == name
        assert by_id[agent_id]["look"] == look
        if personality is not None:
            assert by_id[agent_id]["personality"] == personality


def test_builtin_agents_take_role_config_fields(cfg, builtin) -> None:
    assert set(builtin) == EXPECTED_IDS
    expected_roles = {
        "lead": "lead", "product": "product", "architect": "architect",
        "design": "design", "build": "build", "qa": "qa",
        "security": "security", "release": "release", "review": "review",
        "researcher": "architect", "resolver": "build",
        "merge-tester": "qa", "merge-reviewer": "review",
        "chat": "chat", "intake": "intake",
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
        own = agent.id in ("researcher", "resolver", "merge-tester", "merge-reviewer")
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
