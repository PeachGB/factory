from __future__ import annotations

import copy
import hashlib
import json
import random
from importlib import resources

import pytest

from factory_graph import agents as agents_module
from factory_graph import config as config_module
from factory_graph import pipeline
from factory_graph.api.schema import ChecksNode, PipelineDoc, ProjectDoc, ProjectDocInput


@pytest.fixture(scope="module")
def cfg(tmp_path_factory: pytest.TempPathFactory):
    base = tmp_path_factory.mktemp("factory-config")
    env = {
        "HOME": str(base / "home"),
        "XDG_CONFIG_HOME": str(base / "config"),
        "XDG_STATE_HOME": str(base / "state"),
    }
    return config_module.load(None, env)


@pytest.fixture(scope="module")
def builtin_agents(cfg):
    return agents_module.builtin_agents(cfg)


def _raw(name: str) -> dict:
    text = (
        resources.files("factory_graph")
        .joinpath("builtin", "pipelines", f"{name}.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


def _doc(raw: dict) -> PipelineDoc:
    return PipelineDoc.model_validate(raw)


def _errors(issues) -> list:
    return [issue for issue in issues if issue.severity == "error"]


def _error_codes(issues) -> set[str]:
    return {issue.code for issue in _errors(issues)}


def _node(raw: dict, node_id: str) -> dict:
    return next(node for node in raw["nodes"] if node["id"] == node_id)


def _edge(raw: dict, source: str, outcome: str) -> dict:
    return next(
        edge
        for edge in raw["edges"]
        if edge["from"] == source and edge["on"] == outcome
    )


def _rename_node(raw: dict, old: str, new: str) -> None:
    for node in raw["nodes"]:
        if node["id"] == old:
            node["id"] = new
    for edge in raw["edges"]:
        if edge["from"] == old:
            edge["from"] = new
        if edge["to"] == old:
            edge["to"] = new


def test_builtin_pipelines_validate_with_expected_names(builtin_agents) -> None:
    expected = {
        "classic": ("Clásica", "work"),
        "default": ("Estándar", "work"),
        "devops": ("DevOps", "merge"),
        "research": ("Investigación", "research"),
        "subdivide": ("Subdivisión", "subdivide"),
    }
    for name, (title, kind) in expected.items():
        doc = _doc(_raw(name))
        assert doc.name == title
        assert doc.kind == kind
        issues = pipeline.validate(doc, builtin_agents)
        assert _errors(issues) == [], (name, _errors(issues))
        compiled = pipeline.compile(doc, builtin_agents)
        assert compiled.entry
        assert compiled.terminal


def test_classic_matches_todays_graph(builtin_agents) -> None:
    raw = _raw("classic")
    doc = _doc(raw)
    compiled = pipeline.compile(doc, builtin_agents)
    assert compiled.entry == "plan"
    assert compiled.terminal == "integrate"
    assert compiled.fixer == "build"
    assert compiled.writers == {"build"}
    assert compiled.groups == {}
    assert compiled.must_accept == {"qa", "security", "review"}
    assert compiled.edges == {
        ("plan", "ok"): "product",
        ("product", "ok"): "architect",
        ("architect", "ok"): "design",
        ("design", "ok"): "build",
        ("build", "ok"): "checks",
        ("checks", "pass"): "qa",
        ("checks", "fail"): "build",
        ("qa", "accept"): "security",
        ("qa", "reject"): "build",
        ("security", "accept"): "release",
        ("security", "reject"): "build",
        ("release", "ok"): "review",
        ("review", "accept"): "integrate",
        ("review", "reject"): "build",
        ("integrate", "conflict"): "build",
    }
    optional = {
        node["id"]: node["optional"]
        for node in raw["nodes"]
        if node["type"] == "agent"
    }
    for role in ("product", "architect", "design", "qa", "security", "release"):
        assert optional[role] is True
    for role in ("plan", "build", "review"):
        assert optional[role] is False


def test_default_devops_and_research_compile(builtin_agents) -> None:
    default = pipeline.compile(_doc(_raw("default")), builtin_agents)
    assert default.entry == "plan"
    assert default.terminal == "integrate"
    assert default.writers == {"build"}
    assert default.groups == {"verify": ["qa", "security", "review"]}
    assert default.must_accept == {"qa", "security", "review"}
    assert default.edges[("verify", "accept")] == "integrate"
    assert default.edges[("verify", "reject")] == "build"
    assert default.edges[("checks", "pass")] == "release"

    devops = pipeline.compile(_doc(_raw("devops")), builtin_agents)
    assert devops.entry == "merge"
    assert devops.terminal == "integrate"
    assert devops.fixer == "resolver"
    assert devops.writers == {"resolver"}
    assert devops.groups == {"verify": ["tester", "reviewer"]}
    assert devops.must_accept == {"tester", "reviewer"}

    research = pipeline.compile(_doc(_raw("research")), builtin_agents)
    assert research.entry == "investigate"
    assert research.terminal == "report"
    assert research.fixer is None
    assert research.writers == set()
    assert research.groups == {}
    assert research.must_accept == set()

    subdivide = pipeline.compile(_doc(_raw("subdivide")), builtin_agents)
    assert subdivide.entry == "split-plan"
    assert subdivide.terminal == "split"
    assert subdivide.fixer is None
    assert subdivide.writers == set()
    assert subdivide.groups == {}
    assert subdivide.must_accept == set()
    assert subdivide.roles == {"split-plan": "splitter"}


def test_bundle_is_canonical_and_ignores_layout(builtin_agents) -> None:
    raw = _raw("classic")
    doc = _doc(raw)
    agents = {"build": builtin_agents["build"]}
    skills = {"s1": "Texto con ñandú y ü."}
    packed = pipeline.bundle(doc, agents, skills)
    assert "layout" not in packed["pipeline"]
    assert packed["agents"]["build"]["id"] == "build"
    assert packed["skills"] == skills
    expected_json = json.dumps(
        packed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert pipeline.canonical_json(packed) == expected_json
    assert "ñandú" in expected_json
    digest = hashlib.sha256(expected_json.encode("utf-8")).hexdigest()
    assert pipeline.bundle_hash(doc, agents, skills) == digest
    assert pipeline.bundle_hash(packed) == digest

    moved = copy.deepcopy(raw)
    moved["layout"] = {"plan": {"x": 100, "y": 20}}
    assert pipeline.bundle_hash(_doc(moved), agents, skills) == digest

    changed = copy.deepcopy(skills)
    changed["s1"] = "otro texto"
    assert pipeline.bundle_hash(doc, agents, changed) != digest


def test_warnings_are_not_blocking(builtin_agents) -> None:
    research = _doc(_raw("research"))
    used = {"researcher": builtin_agents["researcher"], "unused": builtin_agents["qa"]}
    issues = pipeline.validate(research, used)
    assert _errors(issues) == []
    warning_codes = {issue.code for issue in issues if issue.severity == "warning"}
    assert "W2" in warning_codes  # no qa/security node
    assert "W3" in warning_codes  # unused agent

    raw = _raw("classic")
    raw_agents = copy.deepcopy(builtin_agents)
    for agent_id, agent in raw_agents.items():
        if len(agent.models) > 1:
            raw_agents[agent_id] = agent.model_copy(
                update={"models": [agent.models[0]]}
            )
    warnings = pipeline.validate(_doc(raw), raw_agents)
    assert _errors(warnings) == []
    assert "W1" in {i.code for i in warnings if i.severity == "warning"}


def _assert_only_rule(raw: dict, builtin_agents, rule: str) -> None:
    issues = pipeline.validate(_doc(raw), builtin_agents)
    assert _error_codes(issues) == {rule}, [
        (issue.code, issue.message) for issue in _errors(issues)
    ]
    with pytest.raises(pipeline.InvalidPipeline) as caught:
        pipeline.compile(_doc(raw), builtin_agents)
    assert {issue.code for issue in caught.value.issues} == {rule}


def test_v1_ids_and_strict_schema(builtin_agents) -> None:
    raw = _raw("classic")
    _rename_node(raw, "plan", "lead")  # reserved engine id
    _assert_only_rule(raw, builtin_agents, "V1")

    raw_schema = _raw("classic")
    raw_schema["extra"] = True
    issues = pipeline.validate(raw_schema, builtin_agents)
    assert _error_codes(issues) == {"V1"}

    raw_duplicate = _raw("classic")
    raw_duplicate["nodes"][1]["id"] = "plan"
    issues = pipeline.validate(raw_duplicate, builtin_agents)
    assert _error_codes(issues) == {"V1"}


def test_v2_entry_and_terminal_shape(builtin_agents) -> None:
    raw = _raw("classic")
    raw["nodes"].insert(
        1,
        {"id": "lead2", "type": "agent", "agent": "lead", "optional": False},
    )
    _edge(raw, "plan", "ok")["to"] = "lead2"
    raw["edges"].append({"from": "lead2", "on": "ok", "to": "product"})
    _assert_only_rule(raw, builtin_agents, "V2")


@pytest.mark.parametrize("kind", ["research", "merge"])
def test_v2_lead_is_refused_outside_work_pipelines(builtin_agents, kind: str) -> None:
    raw = _raw("research" if kind == "research" else "devops")
    if kind == "research":
        _edge(raw, "investigate", "ok")["to"] = "think"
        following = "report"
    else:
        _edge(raw, "checks", "pass")["to"] = "think"
        following = "verify"
    raw["nodes"].append(
        {"id": "think", "type": "agent", "agent": "lead", "optional": False}
    )
    raw["edges"].append({"from": "think", "on": "ok", "to": following})
    issues = pipeline.validate(_doc(raw), builtin_agents)
    assert _error_codes(issues) == {"V2"}
    lead_issues = [issue for issue in _errors(issues) if issue.node_id == "think"]
    assert len(lead_issues) == 1 and "lead" in lead_issues[0].message
    with pytest.raises(pipeline.InvalidPipeline) as caught:
        pipeline.compile(_doc(raw), builtin_agents)
    assert {issue.code for issue in caught.value.issues} == {"V2"}


def test_v2_research_cannot_end_without_a_required_agent(builtin_agents) -> None:
    raw = {
        "schema": 1,
        "id": "research-without-agent",
        "name": "Research",
        "kind": "research",
        "fixer": None,
        "limits": {"build_rounds": 1, "conflict_rounds": 0},
        "layout": {},
        "nodes": [
            {"id": "q", "type": "question", "text": "Which?"},
            {"id": "report", "type": "report"},
        ],
        "edges": [{"from": "q", "on": "answered", "to": "report"}],
    }
    _assert_only_rule(raw, builtin_agents, "V2")

    optional = _raw("research")
    _node(optional, "investigate")["optional"] = True
    _assert_only_rule(optional, builtin_agents, "V2")


def test_v3_missing_outcome_edge(builtin_agents) -> None:
    raw = _raw("classic")
    raw["edges"].remove(_edge(raw, "review", "reject"))
    _assert_only_rule(raw, builtin_agents, "V3")


def test_v4_fixer_must_write(builtin_agents) -> None:
    raw = _raw("classic")
    raw["fixer"] = "review"
    _assert_only_rule(raw, builtin_agents, "V4")


def test_v5_cycle_without_a_writer(builtin_agents) -> None:
    raw = _raw("classic")
    _edge(raw, "checks", "pass")["to"] = "c1"
    raw["nodes"].extend(
        [
            {
                "id": "c1",
                "type": "condition",
                "test": {"field": "round", "op": "gt", "value": 1},
            },
            {
                "id": "c2",
                "type": "condition",
                "test": {"field": "round", "op": "gt", "value": 2},
            },
        ]
    )
    raw["edges"].extend(
        [
            {"from": "c1", "on": "yes", "to": "c2"},
            {"from": "c1", "on": "no", "to": "qa"},
            {"from": "c2", "on": "yes", "to": "c1"},
            {"from": "c2", "on": "no", "to": "qa"},
        ]
    )
    _assert_only_rule(raw, builtin_agents, "V5")


def test_v6_checks_on_every_path(builtin_agents) -> None:
    raw = _raw("classic")
    raw["nodes"].append(
        {
            "id": "maybe",
            "type": "condition",
            "test": {"field": "template", "op": "in", "value": ["feature"]},
        }
    )
    _edge(raw, "plan", "ok")["to"] = "maybe"
    raw["edges"].extend(
        [
            {"from": "maybe", "on": "yes", "to": "product"},
            {"from": "maybe", "on": "no", "to": "review"},
        ]
    )
    _assert_only_rule(raw, builtin_agents, "V6")


def test_v7_review_on_every_path(builtin_agents) -> None:
    raw = _raw("classic")
    _node(raw, "review")["optional"] = True
    _assert_only_rule(raw, builtin_agents, "V7")


def test_v8_rejection_leads_to_new_work(builtin_agents) -> None:
    raw = _raw("classic")
    _edge(raw, "review", "reject")["to"] = "integrate"
    _assert_only_rule(raw, builtin_agents, "V8")


def test_v9_group_membership(builtin_agents) -> None:
    raw = _raw("default")
    raw["nodes"] = [
        node for node in raw["nodes"] if node["id"] not in ("qa", "security")
    ]
    _assert_only_rule(raw, builtin_agents, "V9")


def test_v10_agents_exist_and_are_valid(builtin_agents) -> None:
    raw = _raw("classic")
    _node(raw, "product")["agent"] = "ghost"
    _assert_only_rule(raw, builtin_agents, "V10")

    raw_access = _raw("classic")
    bad_agents = dict(builtin_agents)
    bad_agents["product"] = builtin_agents["product"].model_copy(
        update={"access": "verify"}
    )
    issues = pipeline.validate(_doc(raw_access), bad_agents)
    assert _error_codes(issues) == {"V10"}



def test_v10_self_review_is_reported(builtin_agents) -> None:
    raw = _raw("classic")
    bad_agents = dict(builtin_agents)
    bad_agents["qa"] = builtin_agents["qa"].model_copy(update={"access": "write"})
    issues = pipeline.validate(_doc(raw), bad_agents)
    assert "V10" in _error_codes(issues)


def test_v11_condition_fields_and_availability(builtin_agents) -> None:
    raw = _raw("classic")
    raw["nodes"].append(
        {
            "id": "early",
            "type": "condition",
            "test": {
                "field": "changed_files",
                "op": "any_glob",
                "value": ["*.py"],
            },
        }
    )
    _edge(raw, "plan", "ok")["to"] = "early"
    raw["edges"].extend(
        [
            {"from": "early", "on": "yes", "to": "product"},
            {"from": "early", "on": "no", "to": "product"},
        ]
    )
    _assert_only_rule(raw, builtin_agents, "V11")


def _subdivide_with_node(node: dict, edges: list[dict]) -> dict:
    raw = _raw("subdivide")
    _edge(raw, "split-plan", "ok")["to"] = node["id"]
    raw["nodes"].append(node)
    raw["edges"].extend(edges)
    return raw


def test_v2_subdivide_entry_is_the_only_splitter_agent(builtin_agents) -> None:
    raw = _raw("subdivide")
    raw["nodes"].insert(
        1,
        {"id": "product", "type": "agent", "agent": "product", "optional": False},
    )
    _edge(raw, "split-plan", "ok")["to"] = "product"
    raw["edges"].append({"from": "product", "on": "ok", "to": "split"})
    _assert_only_rule(raw, builtin_agents, "V2")

    wrong_entry = _raw("subdivide")
    _node(wrong_entry, "split-plan")["agent"] = "product"
    issues = pipeline.validate(_doc(wrong_entry), builtin_agents)
    assert _error_codes(issues) == {"V2"}
    assert any("splitter" in issue.message for issue in _errors(issues))


def test_v2_subdivide_has_a_single_split_terminal(builtin_agents) -> None:
    two_splits = _raw("subdivide")
    two_splits["nodes"].append({"id": "split2", "type": "split"})
    _assert_only_rule(two_splits, builtin_agents, "V2")

    missing = _raw("subdivide")
    missing["nodes"] = [
        node for node in missing["nodes"] if node["id"] != "split"
    ]
    missing["edges"] = []
    issues = pipeline.validate(_doc(missing), builtin_agents)
    assert "V2" in _error_codes(issues)
    assert any(
        issue.code == "V2" and "split" in issue.message
        for issue in _errors(issues)
    )


def test_v4_subdivide_has_no_writer_checks_or_fixer(builtin_agents) -> None:
    writer = _raw("subdivide")
    writer["nodes"].insert(
        1,
        {"id": "builder", "type": "agent", "agent": "build", "optional": False},
    )
    _edge(writer, "split-plan", "ok")["to"] = "builder"
    writer["edges"].append({"from": "builder", "on": "ok", "to": "split"})
    issues = pipeline.validate(_doc(writer), builtin_agents)
    assert {"V4"} <= _error_codes(issues)
    assert any(
        issue.code == "V4" and "escriban" in issue.message
        for issue in _errors(issues)
    )

    checks = _subdivide_with_node(
        {"id": "checks", "type": "checks"},
        [
            {"from": "checks", "on": "pass", "to": "split"},
            {"from": "checks", "on": "fail", "to": "split"},
        ],
    )
    _assert_only_rule(checks, builtin_agents, "V4")

    fixed = _raw("subdivide")
    fixed["fixer"] = "split-plan"
    _assert_only_rule(fixed, builtin_agents, "V4")


def test_v2_subdivide_excludes_nodes_of_other_kinds(builtin_agents) -> None:
    question = _subdivide_with_node(
        {"id": "which", "type": "question", "text": "Which?"},
        [{"from": "which", "on": "answered", "to": "split"}],
    )
    _assert_only_rule(question, builtin_agents, "V2")

    condition = _subdivide_with_node(
        {
            "id": "cond",
            "type": "condition",
            "test": {"field": "template", "op": "in", "value": ["feature"]},
        },
        [
            {"from": "cond", "on": "yes", "to": "split"},
            {"from": "cond", "on": "no", "to": "split"},
        ],
    )
    _assert_only_rule(condition, builtin_agents, "V2")

    approval = _subdivide_with_node(
        {"id": "approve", "type": "approval"},
        [
            {"from": "approve", "on": "approved", "to": "split"},
            {"from": "approve", "on": "rejected", "to": "split"},
        ],
    )
    _assert_only_rule(approval, builtin_agents, "V2")

    group = _subdivide_with_node(
        {"id": "team", "type": "group", "label": "Team"},
        [
            {"from": "team", "on": "accept", "to": "split"},
            {"from": "team", "on": "reject", "to": "split"},
        ],
    )
    _assert_only_rule(group, builtin_agents, "V2")

    merge = _subdivide_with_node(
        {"id": "merge", "type": "merge"},
        [
            {"from": "merge", "on": "clean", "to": "split"},
            {"from": "merge", "on": "conflict", "to": "split"},
        ],
    )
    _assert_only_rule(merge, builtin_agents, "V2")

    integrate = _subdivide_with_node(
        {"id": "integrate", "type": "integrate"},
        [{"from": "integrate", "on": "conflict", "to": "split"}],
    )
    _assert_only_rule(integrate, builtin_agents, "V2")

    report = _raw("subdivide")
    _node(report, "split")["type"] = "report"
    issues = pipeline.validate(_doc(report), builtin_agents)
    assert _error_codes(issues) == {"V2"}
    assert any(
        issue.code == "V2" and "report" in issue.message
        for issue in _errors(issues)
    )


def test_project_doc_defaults_subdivide_pipeline() -> None:
    raw = {
        "schema": 1,
        "id": "proj",
        "name": "Proj",
        "repo": "/tmp/proj",
        "mode": "manual",
        "checks": [],
        "extra_ro_paths": [],
        "integration_branch": "factory/integration",
        "pipeline": "default",
        "research_pipeline": "research",
        "devops_pipeline": "devops",
        "try_network": False,
    }
    doc = ProjectDoc.model_validate(raw)
    assert doc.subdivide_pipeline == "subdivide"
    given = ProjectDoc.model_validate({**raw, "subdivide_pipeline": "custom"})
    assert given.subdivide_pipeline == "custom"
    without_id = {key: value for key, value in raw.items() if key != "id"}
    assert ProjectDocInput.model_validate(without_id).subdivide_pipeline == "subdivide"


# --- property test over random documents -----------------------------------

def _random_work(rng: random.Random, doc_id: str) -> dict:
    nodes: list[dict] = [
        {"id": "plan", "type": "agent", "agent": "lead", "optional": False}
    ]
    edges: list[dict] = []
    previous = "plan"
    for role in ("product", "architect", "design"):
        if rng.random() < 0.5:
            nodes.append(
                {"id": role, "type": "agent", "agent": role, "optional": True}
            )
            edges.append({"from": previous, "on": "ok", "to": role})
            previous = role
    if rng.random() < 0.35:
        test = rng.choice(
            [
                {"field": "round", "op": "gt", "value": rng.randint(0, 3)},
                {
                    "field": "template",
                    "op": "in",
                    "value": [rng.choice(["feature", "bug", "refactor", "research", "free"])],
                },
                {
                    "field": "priority",
                    "op": "in",
                    "value": [rng.choice(["high", "normal", "low"])],
                },
                {
                    "field": "planned",
                    "op": "in",
                    "value": [rng.choice(["product", "architect", "design", "qa", "security", "release"])],
                },
            ]
        )
        nodes.append({"id": "pre-cond", "type": "condition", "test": test})
        edges.append({"from": previous, "on": "ok", "to": "pre-cond"})
        edges.append({"from": "pre-cond", "on": "yes", "to": "build"})
        edges.append({"from": "pre-cond", "on": "no", "to": "build"})
    else:
        edges.append({"from": previous, "on": "ok", "to": "build"})

    nodes.append(
        {"id": "build", "type": "agent", "agent": "build", "optional": False}
    )
    nodes.append({"id": "checks", "type": "checks"})
    edges.append({"from": "build", "on": "ok", "to": "checks"})
    edges.append({"from": "checks", "on": "fail", "to": "build"})

    final_target = "ok" if rng.random() < 0.4 else "integrate"
    if final_target == "ok":
        nodes.append({"id": "ok", "type": "approval"})

    if rng.random() < 0.5:
        if rng.random() < 0.5:
            nodes.append(
                {
                    "id": "release",
                    "type": "agent",
                    "agent": "release",
                    "optional": rng.choice([True, False]),
                }
            )
            edges.append({"from": "checks", "on": "pass", "to": "release"})
            edges.append({"from": "release", "on": "ok", "to": "verify"})
        else:
            edges.append({"from": "checks", "on": "pass", "to": "verify"})
        chosen = ["review"]
        for role in ("qa", "security"):
            if rng.random() < 0.6:
                chosen.append(role)
        if len(chosen) < 2:
            chosen.append(rng.choice(["qa", "security"]))
        nodes.append({"id": "verify", "type": "group", "label": "Verify"})
        for role in chosen:
            nodes.append(
                {
                    "id": role,
                    "type": "agent",
                    "agent": role,
                    "optional": False if role == "review" else rng.choice([True, False]),
                    "group": "verify",
                }
            )
        edges.append({"from": "verify", "on": "accept", "to": final_target})
        edges.append({"from": "verify", "on": "reject", "to": "build"})
    else:
        sequence = ["review"]
        for role in ("qa", "security", "release"):
            if rng.random() < 0.6:
                sequence.append(role)
        sequence = [r for r in ("qa", "security", "release", "review") if r in sequence]
        edges.append({"from": "checks", "on": "pass", "to": sequence[0]})
        for index, role in enumerate(sequence):
            nodes.append(
                {
                    "id": role,
                    "type": "agent",
                    "agent": role,
                    "optional": False if role == "review" else rng.choice([True, False]),
                }
            )
            next_id = sequence[index + 1] if index + 1 < len(sequence) else final_target
            if role == "release":
                edges.append({"from": role, "on": "ok", "to": next_id})
            else:
                edges.append({"from": role, "on": "accept", "to": next_id})
                edges.append({"from": role, "on": "reject", "to": "build"})

    if final_target == "ok":
        edges.append({"from": "ok", "on": "approved", "to": "integrate"})
        edges.append({"from": "ok", "on": "rejected", "to": "build"})

    if rng.random() < 0.4:
        nodes.append(
            {
                "id": "post-cond",
                "type": "condition",
                "test": rng.choice(
                    [
                        {
                            "field": "changed_files",
                            "op": "any_glob",
                            "value": [rng.choice(["*.py", "src/*", "docs/*"])],
                        },
                        {
                            "field": "diff_chars",
                            "op": "gt",
                            "value": rng.randint(0, 1000),
                        },
                    ]
                ),
            }
        )
        pass_edge = next(
            edge
            for edge in edges
            if edge["from"] == "checks" and edge["on"] == "pass"
        )
        target = pass_edge["to"]
        pass_edge["to"] = "post-cond"
        edges.append({"from": "post-cond", "on": "yes", "to": target})
        edges.append({"from": "post-cond", "on": "no", "to": target})

    nodes.append({"id": "integrate", "type": "integrate"})
    edges.append({"from": "integrate", "on": "conflict", "to": "build"})
    return {
        "schema": 1,
        "id": doc_id,
        "name": "Random",
        "kind": "work",
        "fixer": "build",
        "limits": {
            "build_rounds": rng.randint(1, 5),
            "conflict_rounds": rng.randint(0, 3),
        },
        "layout": {},
        "nodes": nodes,
        "edges": edges,
    }

def _random_merge(rng: random.Random, doc_id: str) -> dict:
    nodes = [
        {"id": "merge", "type": "merge"},
        {"id": "resolver", "type": "agent", "agent": "resolver", "optional": False},
        {"id": "checks", "type": "checks"},
        {"id": "verify", "type": "group", "label": "Verify"},
        {
            "id": "tester",
            "type": "agent",
            "agent": "merge-tester",
            "optional": rng.choice([True, False]),
            "group": "verify",
        },
        {
            "id": "reviewer",
            "type": "agent",
            "agent": "merge-reviewer",
            "optional": False,
            "group": "verify",
        },
        {"id": "integrate", "type": "integrate"},
    ]
    edges = [
        {"from": "merge", "on": "clean", "to": "checks"},
        {"from": "merge", "on": "conflict", "to": "resolver"},
        {"from": "resolver", "on": "ok", "to": "checks"},
        {"from": "checks", "on": "pass", "to": "verify"},
        {"from": "checks", "on": "fail", "to": "resolver"},
        {"from": "verify", "on": "accept", "to": "integrate"},
        {"from": "verify", "on": "reject", "to": "resolver"},
        {"from": "integrate", "on": "conflict", "to": "resolver"},
    ]
    return {
        "schema": 1,
        "id": doc_id,
        "name": "Random merge",
        "kind": "merge",
        "fixer": "resolver",
        "limits": {
            "build_rounds": rng.randint(1, 5),
            "conflict_rounds": rng.randint(0, 3),
        },
        "layout": {},
        "nodes": nodes,
        "edges": edges,
    }


def _random_research(rng: random.Random, doc_id: str) -> dict:
    nodes = [
        {
            "id": "investigate",
            "type": "agent",
            "agent": "researcher",
            "optional": False,
        }
    ]
    edges: list[dict] = []
    if rng.random() < 0.5:
        field = rng.choice(["template", "priority", "round"])
        if field == "round":
            test = {"field": "round", "op": "gt", "value": 1}
        elif field == "template":
            test = {"field": "template", "op": "in", "value": ["feature"]}
        else:
            test = {"field": "priority", "op": "in", "value": ["high"]}
        nodes.append({"id": "intake-cond", "type": "condition", "test": test})
        edges.append({"from": "investigate", "on": "ok", "to": "intake-cond"})
        edges.append({"from": "intake-cond", "on": "yes", "to": "report"})
        edges.append({"from": "intake-cond", "on": "no", "to": "report"})
    else:
        edges.append({"from": "investigate", "on": "ok", "to": "report"})
    nodes.append({"id": "report", "type": "report"})
    return {
        "schema": 1,
        "id": doc_id,
        "name": "Random research",
        "kind": "research",
        "limits": {"build_rounds": 1, "conflict_rounds": 0},
        "layout": {},
        "nodes": nodes,
        "edges": edges,
    }

def _mutate(rng: random.Random, raw: dict) -> None:
    if rng.random() < 0.35:
        bad = [e for e in raw["edges"] if e["on"] in ("reject", "fail", "conflict")]
        if bad:
            rng.choice(bad)["to"] = "integrate"
            return
    if rng.random() < 0.2 and raw["edges"]:
        raw["edges"].pop(rng.randrange(len(raw["edges"])))


def _paths_bounded(compiled: pipeline.Compiled, max_steps: int):
    outgoing: dict[str, list[tuple[str, str]]] = {}
    for (source, outcome), target in compiled.edges.items():
        outgoing.setdefault(source, []).append((outcome, target))
    paths: list[tuple[list[tuple[str, str, str]], str]] = []

    def walk(node: str, steps: list[tuple[str, str, str]], remaining: int) -> None:
        if node == compiled.terminal:
            paths.append((list(steps), node))
        if remaining <= 0:
            return
        for outcome, target in outgoing.get(node, ()):
            steps.append((node, outcome, target))
            walk(target, steps, remaining - 1)
            steps.pop()

    walk(compiled.entry, [], max_steps)
    return paths


def _simple_cycles(compiled: pipeline.Compiled) -> list[list[str]]:
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in compiled.nodes}
    for (source, _), target in compiled.edges.items():
        if target not in adjacency[source]:
            adjacency[source].append(target)
    for node_id in adjacency:
        adjacency[node_id].sort()
    cycles: list[list[str]] = []
    for start in sorted(adjacency):
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            node, path = stack.pop()
            for nxt in adjacency.get(node, ()):
                if nxt == start:
                    cycles.append(path)
                elif nxt > start and nxt not in path:
                    stack.append((nxt, path + [nxt]))
    return cycles


def test_property_random_valid_pipelines_keep_guarantees(builtin_agents) -> None:
    rng = random.Random(20261227)
    valid = 0
    total_paths = 0
    total_cycles = 0
    for index in range(140):
        kind = rng.choices(
            ["work", "merge", "research"], weights=[6, 2, 2]
        )[0]
        if kind == "work":
            raw = _random_work(rng, f"p{index}")
        elif kind == "merge":
            raw = _random_merge(rng, f"p{index}")
        else:
            raw = _random_research(rng, f"p{index}")
        _mutate(rng, raw)
        try:
            doc = PipelineDoc.model_validate(raw)
        except Exception:
            continue
        issues = pipeline.validate(doc, builtin_agents)
        if _errors(issues):
            continue
        valid += 1
        compiled = pipeline.compile(doc, builtin_agents)
        checks_ids = {
            node.id
            for node in compiled.nodes.values()
            if isinstance(node, ChecksNode)
        }
        for steps, terminal in _paths_bounded(
            compiled, max_steps=2 * len(compiled.nodes) + 2
        ):
            total_paths += 1
            node_seq = [compiled.entry]
            outcomes: list[str] = []
            for source, outcome, target in steps:
                assert source == node_seq[-1]
                outcomes.append(outcome)
                node_seq.append(target)
            assert node_seq[-1] == terminal
            last_write = -1
            for position, node_id in enumerate(node_seq):
                if node_id in compiled.writers:
                    last_write = position
            checks_after = any(
                position > last_write
                and node_id in checks_ids
                and outcomes[position] == "pass"
                for position in range(len(outcomes))
                for node_id in [node_seq[position]]
            )
            # Research documents have no writes and no checks by V4.
            if checks_ids:
                assert checks_after, (raw, steps, last_write)
            accepted: set[str] = set()
            for position, outcome in enumerate(outcomes):
                if position <= last_write or outcome != "accept":
                    continue
                node_id = node_seq[position]
                if node_id in compiled.must_accept:
                    accepted.add(node_id)
                if node_id in compiled.groups:
                    for member in compiled.groups[node_id]:
                        if member in compiled.must_accept:
                            accepted.add(member)
            assert compiled.must_accept <= accepted, (
                raw,
                steps,
                compiled.must_accept,
                accepted,
            )

        for cycle in _simple_cycles(compiled):
            total_cycles += 1
            assert any(node_id in compiled.writers for node_id in cycle), (
                raw,
                cycle,
                compiled.writers,
            )

    assert valid >= 20
    assert total_paths > 0
    assert total_cycles > 0
