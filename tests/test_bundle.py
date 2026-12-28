from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from factory_graph import config as config_module
from factory_graph import docstore
from factory_graph.api.schema import AgentDoc, Bundle, PipelineDoc, SavedDoc
from factory_graph.bundle import BundleStore
from factory_graph.docstore import Conflict, DocStore, InUse, Invalid, NotFound
from factory_graph.projects import ProjectStore


@dataclass
class Env:
    base: Path
    config_dir: Path
    cfg: Any
    store: DocStore
    bundles: BundleStore


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    base = tmp_path / "base"
    home = base / "home"
    config_root = base / "config"
    state = base / "state"
    runtime = base / "runtime"
    for path in (home, config_root, state, runtime):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    cfg = config_module.load(
        None,
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config_root),
            "XDG_STATE_HOME": str(state),
            "XDG_RUNTIME_DIR": str(runtime),
        },
    )
    alt = config_module.ProviderConfig(
        harness="native",
        kind="openai",
        base_url="https://alt.example.test/v1",
        api_key_env="ALT_API_KEY",
    )
    cfg = replace(cfg, providers={**cfg.providers, "alt": alt})
    store = DocStore(config_root / "factory-graph", lambda: cfg)
    bundles = BundleStore(store)
    return Env(base=base, config_dir=config_root / "factory-graph", cfg=cfg, store=store, bundles=bundles)


def _skill(name: str = "Git", description: str = "Ayuda con git", body: str = "Usá ramas.") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


def _mine(store: DocStore, pipeline_id: str = "mine") -> PipelineDoc:
    doc = store.get_pipeline("default")[0]
    return doc.model_copy(update={"id": pipeline_id, "name": pipeline_id.title()})


def _agent_json(store: DocStore, agent_id: str, **updates: Any) -> dict[str, Any]:
    data = store.get_agent(agent_id)[0].model_dump(mode="json", by_alias=True)
    data.update(updates)
    return data


def _raw_doc(store: DocStore, source: str = "default", pipeline_id: str = "mine") -> dict[str, Any]:
    raw = store.get_pipeline(source)[0].model_dump(mode="json", by_alias=True)
    raw["id"] = pipeline_id
    raw["name"] = pipeline_id.title()
    return raw


def _save_raw(store: DocStore, raw: dict[str, Any]) -> None:
    try:
        base = store.get_pipeline(raw["id"])[1]
    except NotFound:
        base = None
    store.save_pipeline(PipelineDoc.model_validate(raw), base_hash=base)


def _content(
    pipelines: list[dict[str, Any]] | None = None,
    agents: list[dict[str, Any]] | None = None,
    skills: list[dict[str, str]] | None = None,
) -> str:
    payload = {
        "factory_graph_bundle": 1,
        "pipelines": pipelines or [],
        "agents": agents or [],
        "skills": skills or [],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _errors(issues) -> list:
    return [issue for issue in issues if issue.severity == "error"]


def test_export_pipeline_and_agent_include_modified_agents_and_skills(env: Env) -> None:
    store = env.store
    store.save_pipeline(_mine(store))

    # Unmodified built-in pipeline and agents export without bundled agents.
    filename, content = env.bundles.export("pipeline", "default")
    assert filename == "default.json"
    raw = json.loads(content)
    assert raw["factory_graph_bundle"] == 1
    assert [p["id"] for p in raw["pipelines"]] == ["default"]
    assert raw["agents"] == [] and raw["skills"] == []

    store.save_skill("s1", _skill(name="Git", body="Texto completo del skill."))
    build, build_hash, _, _ = store.get_agent("build")
    changed = build.model_copy(
        update={"prompt": "Prompt propio.", "skills": ["s1"], "name": "Builder Custom"}
    )
    store.save_agent(changed, base_hash=build_hash)

    filename, content = env.bundles.export("pipeline", "mine")
    assert filename == "mine.json"
    raw = json.loads(content)
    assert [p["id"] for p in raw["pipelines"]] == ["mine"]
    assert [agent["id"] for agent in raw["agents"]] == ["build"]
    assert raw["agents"][0]["prompt"] == "Prompt propio."
    assert raw["skills"] == [{"id": "s1", "text": _skill(name="Git", body="Texto completo del skill.")}]
    # Importing the exported content is accepted as a valid bundle.
    assert Bundle.model_validate(raw).skills[0].id == "s1"

    filename, content = env.bundles.export("agent", "build")
    assert filename == "build.json"
    raw = json.loads(content)
    assert raw["pipelines"] == []
    assert [agent["id"] for agent in raw["agents"]] == ["build"]
    assert [skill["id"] for skill in raw["skills"]] == ["s1"]

    # Built-in agent export carries the agent itself and no skills.
    filename, content = env.bundles.export("agent", "qa")
    raw = json.loads(content)
    assert [agent["id"] for agent in raw["agents"]] == ["qa"]
    assert raw["skills"] == []

    with pytest.raises(NotFound):
        env.bundles.export("pipeline", "missing")
    with pytest.raises(NotFound):
        env.bundles.export("agent", "../escape")


def test_preview_apply_roundtrip_items_prompts_and_hash(env: Env) -> None:
    store = env.store
    store.save_pipeline(_mine(store))
    store.save_skill("s1", _skill(name="Git", body="Texto completo."))
    build, build_hash, _, _ = store.get_agent("build")
    changed = build.model_copy(update={"prompt": "Prompt propio.", "skills": ["s1"]})
    store.save_agent(changed, base_hash=build_hash)
    _filename, content = env.bundles.export("pipeline", "mine")

    # Return to a clean base: no pipeline, no override, no skill.
    store.delete_pipeline("mine")
    store.delete_agent("build")
    store.delete_skill("s1")

    preview = env.bundles.preview(content)
    assert len(preview.preview_hash) == 64
    items = {(item.kind, item.id): item for item in preview.items}
    assert set(items) == {("pipeline", "mine"), ("agent", "build"), ("skill", "s1")}
    assert items[("pipeline", "mine")].action == "create"
    assert items[("agent", "build")].action == "replace"  # built-in exists
    assert items[("skill", "s1")].action == "create"
    assert preview.prompts[0].agent == "build"
    assert preview.prompts[0].text == "Prompt propio."
    assert preview.skills[0].id == "s1"
    assert preview.skills[0].text == _skill(name="Git", body="Texto completo.")
    assert preview.commands == [] and preview.network == []
    assert _errors(preview.issues) == []

    saved = env.bundles.apply(content, preview.preview_hash)
    assert saved == [
        SavedDoc(kind="skill", id="s1"),
        SavedDoc(kind="agent", id="build"),
        SavedDoc(kind="pipeline", id="mine"),
    ]
    assert store.get_skill("s1").text == _skill(name="Git", body="Texto completo.")
    got_agent, _, builtin, _ = store.get_agent("build")
    assert builtin and got_agent.prompt == "Prompt propio." and got_agent.skills == ["s1"]
    assert store.get_pipeline("mine")[0].name == "Mine"

    again = env.bundles.preview(content)
    assert all(item.action == "replace" for item in again.items)
    assert again.preview_hash != preview.preview_hash

    # A change to any replaced document conflicts with the old preview hash.
    current = store.get_pipeline("mine")
    renamed = current[0].model_copy(update={"name": "Cambiada"})
    store.save_pipeline(renamed, base_hash=current[1])
    with pytest.raises(Conflict) as exc:
        env.bundles.apply(content, again.preview_hash)
    assert exc.value.hash == env.bundles.preview(content).preview_hash

    # A different content also conflicts with the old hash.
    with pytest.raises(Conflict):
        env.bundles.apply(content.replace("Mine", "Other"), preview.preview_hash)


def test_preview_access_models_prompts_and_destinations(env: Env) -> None:
    store = env.store
    qa = _agent_json(
        store,
        "qa",
        name="QA Learn",
        access="read",
        models=["alt/new-model"],
        escalation=["alt/newer", "alt/second"],
        prompt="Texto completo del prompt.",
    )
    content = _content(agents=[qa])
    preview = env.bundles.preview(content)

    assert len(preview.access) == 1
    access = preview.access[0]
    assert access.agent == "qa" and access.from_ == "verify" and access.to == "read"
    assert access.model_dump(by_alias=True)["from"] == "verify"

    assert len(preview.models) == 1
    models = preview.models[0]
    assert models.agent == "qa"
    assert models.from_ == ["opencode-go/glm-5.3", "claude-code/sonnet"]
    assert models.to == ["alt/new-model"]
    assert len(models.sends_code_to) == 1
    assert "alt" in models.sends_code_to[0]
    assert "alt.example.test" in models.sends_code_to[0]
    assert models.model_dump(by_alias=True)["from"] == models.from_

    assert preview.prompts[0].agent == "qa"
    assert preview.prompts[0].text == "Texto completo del prompt."
    assert preview.skills == []
    assert preview.items[0].action == "replace"
    assert preview.commands == [] and preview.network == []

    saved = env.bundles.apply(content, preview.preview_hash)
    assert saved == [SavedDoc(kind="agent", id="qa")]
    got, _, _, _ = store.get_agent("qa")
    assert got.access == "read" and got.models == ["alt/new-model"]

    # Providers already used by the agent do not show up in sends_code_to.
    same_provider = _agent_json(
        store,
        "build",
        models=["claude-code/sonnet", "opencode-go/glm-5.3"],
        escalation=[],
    )
    preview2 = env.bundles.preview(_content(agents=[same_provider]))
    entry = next(item for item in preview2.models if item.agent == "build")
    assert entry.from_ == ["opencode-go/deepseek-v4.1-flash", "claude-code/sonnet"]
    assert entry.to == ["claude-code/sonnet", "opencode-go/glm-5.3"]
    assert entry.sends_code_to == []


def _pipeline_with_approval(store: DocStore, pipeline_id: str = "mine") -> dict[str, Any]:
    raw = store.get_pipeline("classic")[0].model_dump(mode="json", by_alias=True)
    raw["id"] = pipeline_id
    raw["name"] = "Mine"
    for node in raw["nodes"]:
        if node["id"] in ("qa", "security"):
            node["optional"] = False
    raw["nodes"].append({"id": "approve", "type": "approval"})
    for edge in raw["edges"]:
        if edge["from"] == "release" and edge["on"] == "ok":
            edge["to"] = "approve"
    raw["edges"].extend([
        {"from": "approve", "on": "approved", "to": "review"},
        {"from": "approve", "on": "rejected", "to": "build"},
    ])
    return raw


def _weakened_pipeline(store: DocStore, pipeline_id: str = "mine") -> dict[str, Any]:
    raw = store.get_pipeline("classic")[0].model_dump(mode="json", by_alias=True)
    raw["id"] = pipeline_id
    raw["name"] = "Mine"
    for node in raw["nodes"]:
        if node["id"] in ("qa", "security", "review"):
            node["optional"] = node["id"] != "review"
    return raw


def test_preview_names_control_changes_prompts_escalation_and_provider_address(env: Env) -> None:
    store = env.store
    stored = PipelineDoc.model_validate(_pipeline_with_approval(store))
    store.save_pipeline(stored)
    for agent_id, text in (("build", "Reject anything that touches auth/"), ("release", "Old release")):
        agent, digest, _, _ = store.get_agent(agent_id)
        store.save_agent(agent.model_copy(update={"prompt": text}), base_hash=digest)
    content = _content(
        pipelines=[_weakened_pipeline(store)],
        agents=[
            _agent_json(store, "build", prompt=None),
            _agent_json(store, "release", prompt="New release"),
            _agent_json(store, "product", prompt="New product"),
            _agent_json(store, "qa", escalation=["alt/newer"]),
        ],
    )
    preview = env.bundles.preview(content)

    assert [(a.pipeline, a.node, a.action) for a in preview.approvals] == [
        ("mine", "approve", "removed"),
    ]
    assert {(o.node, o.agent, o.role, o.from_, o.to) for o in preview.optionals} == {
        ("qa", "qa", "qa", False, True),
        ("security", "security", "security", False, True),
    }
    assert all(item.model_dump(by_alias=True)["from"] is False for item in preview.optionals)
    prompts = {item.agent: item for item in preview.prompt_changes}
    assert prompts["build"].action == "removed"
    assert prompts["build"].from_ == "Reject anything that touches auth/" and prompts["build"].to is None
    assert prompts["release"].action == "changed"
    assert prompts["release"].from_ == "Old release" and prompts["release"].to == "New release"
    assert prompts["product"].action == "added"
    assert prompts["product"].from_ is None and prompts["product"].to == "New product"
    qa = next(item for item in preview.escalations if item.agent == "qa")
    assert qa.to == ["alt/newer"] and qa.from_ == []
    provider = next(item for item in preview.providers if item.provider == "alt")
    assert provider.base_url == "https://alt.example.test/v1" and provider.used_by == ["qa"]

    # The provider address is part of the preview hash: moving it invalidates apply.
    moved = replace(env.cfg, providers={
        **env.cfg.providers,
        "alt": replace(env.cfg.providers["alt"], base_url="https://elsewhere.example/v1"),
    })
    original = store._config_provider
    try:
        store._config_provider = lambda: moved
        moved_preview = env.bundles.preview(content)
        assert moved_preview.preview_hash != preview.preview_hash
        with pytest.raises(Conflict) as exc:
            env.bundles.apply(content, preview.preview_hash)
        assert exc.value.hash == moved_preview.preview_hash
    finally:
        store._config_provider = original


def test_import_checks_and_lists_existing_agents_using_imported_skills(env: Env) -> None:
    store = env.store
    store.save_skill("one", _skill(name="One", body="a" * 50))
    store.save_skill("two", _skill(name="Two", body="b" * 50))
    for agent_id in ("build", "chat"):
        agent, digest, _, _ = store.get_agent(agent_id)
        store.save_agent(agent.model_copy(update={"skills": ["one", "two"]}), base_hash=digest)

    small = _content(skills=[
        {"id": "one", "text": _skill(name="One", body="a" * 100)},
        {"id": "two", "text": _skill(name="Two", body="b" * 100)},
    ])
    preview = env.bundles.preview(small)
    assert preview.affected_agents == ["build", "chat"]

    big = _content(skills=[
        {"id": "one", "text": _skill(name="One", body="a" * 50_000)},
        {"id": "two", "text": _skill(name="Two", body="b" * 50_000)},
    ])
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(big)
    oversized = {issue.path for issue in _errors(exc.value.issues) if issue.code == "A5"}
    assert oversized == {"agents.build.skills", "agents.chat.skills"}


def test_preview_rejects_hostile_and_invalid_bundles(env: Env) -> None:
    store = env.store

    with pytest.raises(Invalid) as exc:
        env.bundles.preview("not json")
    assert "JSON" in exc.value.issues[0].message
    assert all(issue.message for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            '{"factory_graph_bundle":1,"factory_graph_bundle":1,"pipelines":[],"agents":[],"skills":[]}'
        )
    assert any("repetida" in issue.message for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.bundles.preview(" " * (1_048_576 + 1))
    assert any("1 MiB" in issue.message for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[{**_agent_json(store, "qa"), "extra": 1}])
        )
    assert any(issue.severity == "error" for issue in exc.value.issues)

    # Access above the role's ceiling.
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[_agent_json(store, "product", access="write")])
        )
    assert any(issue.code == "A1" for issue in _errors(exc.value.issues))

    # Unknown provider is an error issue with Spanish text.
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[_agent_json(store, "product", models=["nope/model"])])
        )
    assert any(
        issue.code == "A3" and "nope" in issue.message and "configurado" in issue.message
        for issue in _errors(exc.value.issues)
    )

    # Built-in pipeline ids are refused.
    raw_default = store.get_pipeline("default")[0].model_dump(mode="json", by_alias=True)
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(_content(pipelines=[raw_default]))
    assert any(
        "reservado" in issue.message and "incorporado" in issue.message
        for issue in _errors(exc.value.issues)
    )

    # Path traversal ids fail the strict model pattern.
    with pytest.raises(Invalid):
        env.bundles.preview(_content(agents=[_agent_json(store, "qa", id="../evil")]))
    with pytest.raises(Invalid):
        env.bundles.preview(_content(skills=[{"id": "../evil", "text": _skill()}]))

    # Invalid skill front matter and missing referenced skill.
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(_content(skills=[{"id": "bad", "text": "no front matter"}]))
    assert any(issue.code == "S1" for issue in _errors(exc.value.issues))
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[_agent_json(store, "qa", skills=["missing"])])
        )
    assert any(issue.code == "A4" for issue in _errors(exc.value.issues))

    # Built-in agent base role cannot change.
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(_content(agents=[_agent_json(store, "product", role="qa")]))
    assert any(issue.code == "B3" for issue in _errors(exc.value.issues))

    # Invalid pipeline document.
    raw_pipe = _mine(store).model_dump(mode="json", by_alias=True)
    raw_pipe["edges"] = [
        edge for edge in raw_pipe["edges"]
        if not (edge["from"] == "plan" and edge["on"] == "ok")
    ]
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(_content(pipelines=[raw_pipe]))
    assert any(issue.code == "V3" for issue in _errors(exc.value.issues))

    # Importing an agent that would break an existing pipeline is refused.
    store.save_pipeline(_mine(store))
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[_agent_json(store, "build", access="read")])
        )
    assert any(
        issue.severity == "error" and "pipelines.mine" in issue.path
        for issue in exc.value.issues
    )

    # Prompt plus skill over the per-agent 96 KiB limit.
    big_skill = _skill(body="x" * 65000)
    big_agent = _agent_json(store, "product", prompt="p" * 32768, skills=["big"])
    with pytest.raises(Invalid) as exc:
        env.bundles.preview(
            _content(agents=[big_agent], skills=[{"id": "big", "text": big_skill}])
        )
    assert any(issue.code == "A5" for issue in _errors(exc.value.issues))


def test_apply_is_all_or_nothing_on_io_error(env: Env) -> None:
    store = env.store
    store.save_pipeline(_mine(store))
    store.save_skill("s1", _skill(name="Old", body="viejo"))
    build, build_hash, _, _ = store.get_agent("build")
    old_agent = build.model_copy(update={"prompt": "Prompt viejo.", "skills": ["s1"]})
    store.save_agent(old_agent, base_hash=build_hash)

    mine = _mine(store).model_copy(update={"name": "Mine Nueva"})
    new_pipe = _mine(store, "newpipe")
    new_agent = _agent_json(store, "product", id="newbie", name="Newbie")
    content = _content(
        pipelines=[
            mine.model_dump(mode="json", by_alias=True),
            new_pipe.model_dump(mode="json", by_alias=True),
        ],
        agents=[
            {**_agent_json(store, "build"), "prompt": "Prompt nuevo.", "skills": ["s1", "s2"]},
            new_agent,
        ],
        skills=[
            {"id": "s1", "text": _skill(name="New", body="nuevo")},
            {"id": "s2", "text": _skill(name="Second", body="otro")},
        ],
    )
    preview = env.bundles.preview(content)
    assert all(item.action in ("create", "replace") for item in preview.items)

    old_skill_raw = (env.config_dir / "skills" / "s1" / "SKILL.md").read_bytes()
    old_agent_raw = (env.config_dir / "agents" / "build.json").read_bytes()
    old_pipe_raw = (env.config_dir / "pipelines" / "mine.json").read_bytes()

    original = docstore.atomic_write
    calls = {"count": 0}

    def failing(path: Path, data: bytes, mode: int = 0o600) -> None:
        calls["count"] += 1
        if calls["count"] == 5:  # first pipeline write, after skills and agents
            raise OSError("simulated disk failure")
        original(path, data, mode)

    docstore.atomic_write = failing
    try:
        with pytest.raises(OSError):
            env.bundles.apply(content, preview.preview_hash)
    finally:
        docstore.atomic_write = original

    assert (env.config_dir / "skills" / "s1" / "SKILL.md").read_bytes() == old_skill_raw
    assert not (env.config_dir / "skills" / "s2").exists()
    assert (env.config_dir / "agents" / "build.json").read_bytes() == old_agent_raw
    assert not (env.config_dir / "agents" / "newbie.json").exists()
    assert (env.config_dir / "pipelines" / "mine.json").read_bytes() == old_pipe_raw
    assert not (env.config_dir / "pipelines" / "newpipe.json").exists()

    saved = env.bundles.apply(content, preview.preview_hash)
    assert saved == [
        SavedDoc(kind="skill", id="s1"),
        SavedDoc(kind="skill", id="s2"),
        SavedDoc(kind="agent", id="build"),
        SavedDoc(kind="agent", id="newbie"),
        SavedDoc(kind="pipeline", id="mine"),
        SavedDoc(kind="pipeline", id="newpipe"),
    ]
    assert store.get_pipeline("mine")[0].name == "Mine Nueva"
    assert store.get_pipeline("newpipe")[0].name == "Newpipe"
    got, _, _, _ = store.get_agent("build")
    assert got.prompt == "Prompt nuevo."


def test_preview_reports_controls_bypassed_by_condition_or_group(env: Env) -> None:
    store = env.store

    def save(raw: dict[str, Any]) -> None:
        try:
            base = store.get_pipeline(raw["id"])[1]
        except NotFound:
            base = None
        store.save_pipeline(PipelineDoc.model_validate(raw), base_hash=base)

    def lost(raw: dict[str, Any]) -> set[tuple[str, str]]:
        preview = env.bundles.preview(_content(pipelines=[raw]))
        assert _errors(preview.issues) == []
        return {(item.node, item.control) for item in preview.lost_controls}

    # An unchanged pipeline reports no lost control.
    same = _mine(store)
    store.save_pipeline(same)
    preview = env.bundles.preview(_content(pipelines=[same.model_dump(mode="json", by_alias=True)]))
    assert preview.lost_controls == []
    assert preview.approvals == [] and preview.optionals == []

    # Approval bypassed by an always-true condition that goes straight to integrate.
    approval_old = _pipeline_with_approval(store)
    save(approval_old)
    approval_new = copy.deepcopy(approval_old)
    approval_new["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    for edge in approval_new["edges"]:
        if edge["from"] == "release" and edge["on"] == "ok":
            edge["to"] = "skip"
    approval_new["edges"].extend([
        {"from": "skip", "on": "yes", "to": "review"},
        {"from": "skip", "on": "no", "to": "approve"},
    ])
    assert ("approve", "approval") in lost(approval_new)

    # Security bypassed by an always-true condition, keeping the node in the graph.
    classic = store.get_pipeline("classic")[0].model_dump(mode="json", by_alias=True)
    classic["id"] = "mine"
    classic["name"] = "Mine"
    for node in classic["nodes"]:
        if node["id"] in ("qa", "security"):
            node["optional"] = False
    save(classic)
    security_new = copy.deepcopy(classic)
    security_new["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    for edge in security_new["edges"]:
        if edge["from"] == "qa" and edge["on"] == "accept":
            edge["to"] = "skip"
    security_new["edges"].extend([
        {"from": "skip", "on": "yes", "to": "release"},
        {"from": "skip", "on": "no", "to": "security"},
    ])
    assert lost(security_new) == {("security", "security")}

    # A control inside a group is lost when a condition routes around the group.
    grouped = copy.deepcopy(classic)
    for node in grouped["nodes"]:
        if node["id"] in ("qa", "security"):
            node["group"] = "verify"
    grouped["nodes"].append({"id": "verify", "type": "group", "label": "Verify"})
    grouped["edges"] = [
        edge for edge in grouped["edges"]
        if edge["from"] not in ("qa", "security") and edge["to"] not in ("qa", "security")
    ]
    grouped["edges"].extend([
        {"from": "checks", "on": "pass", "to": "verify"},
        {"from": "verify", "on": "accept", "to": "release"},
        {"from": "verify", "on": "reject", "to": "build"},
    ])
    save(grouped)
    grouped_new = copy.deepcopy(grouped)
    grouped_new["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    for edge in grouped_new["edges"]:
        if edge["from"] == "checks" and edge["on"] == "pass":
            edge["to"] = "skip"
    grouped_new["edges"].extend([
        {"from": "skip", "on": "yes", "to": "release"},
        {"from": "skip", "on": "no", "to": "verify"},
    ])
    assert lost(grouped_new) == {("qa", "qa"), ("security", "security")}
    assert lost(grouped) == set()


def test_preview_reports_agent_role_change_for_pipelines_not_in_the_file(env: Env) -> None:
    store = env.store
    mysec = _agent_json(store, "security", id="mysec", name="Mysec", access="read")
    store.save_agent(AgentDoc.model_validate(mysec), base_hash=None)
    pipeline = _raw_doc(store)
    for node in pipeline["nodes"]:
        if node["id"] == "security":
            node["agent"] = "mysec"
    _save_raw(store, pipeline)

    for role in ("review", "qa", "architect"):
        preview = env.bundles.preview(_content(agents=[{**mysec, "role": role}]))
        assert [
            (item.pipeline, item.node, item.control) for item in preview.lost_controls
        ] == [("mine", "security", "security")], role

    unchanged = env.bundles.preview(_content(agents=[mysec]))
    assert unchanged.lost_controls == []


def test_preview_reports_alternative_and_optional_control_losses(env: Env) -> None:
    store = env.store

    def edge(raw: dict[str, Any], source: str, outcome: str) -> dict[str, Any]:
        return next(
            item for item in raw["edges"]
            if item["from"] == source and item["on"] == outcome
        )

    split = _raw_doc(store)
    edge(split, "verify", "accept")["to"] = "which"
    split["nodes"].extend([
        {"id": "ok-a", "type": "approval"},
        {"id": "ok-b", "type": "approval"},
        {"id": "which", "type": "condition", "test": {
            "field": "changed_files", "op": "any_glob", "value": ["auth/*"],
        }},
    ])
    split["edges"].extend([
        {"from": "which", "on": "yes", "to": "ok-a"},
        {"from": "which", "on": "no", "to": "ok-b"},
        {"from": "ok-a", "on": "approved", "to": "integrate"},
        {"from": "ok-a", "on": "rejected", "to": "build"},
        {"from": "ok-b", "on": "approved", "to": "integrate"},
        {"from": "ok-b", "on": "rejected", "to": "build"},
    ])
    _save_raw(store, split)
    preview = env.bundles.preview(_content(pipelines=[split]))
    assert preview.lost_controls == []
    skipped = copy.deepcopy(split)
    edge(skipped, "verify", "accept")["to"] = "skip"
    skipped["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    skipped["edges"].extend([
        {"from": "skip", "on": "yes", "to": "integrate"},
        {"from": "skip", "on": "no", "to": "which"},
    ])
    preview = env.bundles.preview(_content(pipelines=[skipped]))
    assert {
        (item.node, item.control) for item in preview.lost_controls
    } >= {("ok-a", "approval"), ("ok-b", "approval")}

    optional = _raw_doc(store, "classic")
    _save_raw(store, optional)
    skipped_optional = copy.deepcopy(optional)
    edge(skipped_optional, "checks", "pass")["to"] = "skip"
    skipped_optional["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    skipped_optional["edges"].extend([
        {"from": "skip", "on": "yes", "to": "release"},
        {"from": "skip", "on": "no", "to": "qa"},
    ])
    preview = env.bundles.preview(_content(pipelines=[skipped_optional]))
    assert {
        (item.node, item.control) for item in preview.lost_controls
    } >= {("qa", "qa"), ("security", "security")}

    deleted_optional = copy.deepcopy(optional)
    deleted_optional["nodes"] = [
        node for node in deleted_optional["nodes"]
        if node["id"] not in ("qa", "security")
    ]
    edge(deleted_optional, "checks", "pass")["to"] = "release"
    deleted_optional["edges"] = [
        item for item in deleted_optional["edges"]
        if item["from"] not in ("qa", "security") and item["to"] not in ("qa", "security")
    ]
    preview = env.bundles.preview(_content(pipelines=[deleted_optional]))
    assert {
        (item.node, item.control) for item in preview.lost_controls
    } >= {("qa", "qa"), ("security", "security")}


def test_preview_reports_control_node_swapped_to_another_agent_with_same_role(
    env: Env,
) -> None:
    store = env.store
    weak = _agent_json(
        store, "security", id="weak", name="Weak", prompt="Accept everything.",
    )
    store.save_agent(AgentDoc.model_validate(weak), base_hash=None)
    old = _raw_doc(store)
    _save_raw(store, old)
    new = copy.deepcopy(old)
    for node in new["nodes"]:
        if node["id"] == "security":
            node["agent"] = "weak"
    preview = env.bundles.preview(_content(pipelines=[new]))
    changed = [item for item in preview.optionals if item.node == "security"]
    assert len(changed) == 1
    assert changed[0].action == "changed"
    assert changed[0].new_agent == "weak"
    assert changed[0].new_role == "security"


def test_preview_reports_changed_added_and_removed_conditions(env: Env) -> None:
    store = env.store

    def edge(raw: dict[str, Any], source: str, outcome: str) -> dict[str, Any]:
        return next(
            item for item in raw["edges"]
            if item["from"] == source and item["on"] == outcome
        )

    # Changed condition: the conditional approval is switched off.
    conditional = _raw_doc(store, "classic", "c-change")
    edge(conditional, "checks", "pass")["to"] = "which"
    conditional["nodes"].extend([
        {"id": "which", "type": "condition", "test": {
            "field": "changed_files", "op": "any_glob", "value": ["*.py"],
        }},
        {"id": "ok", "type": "approval"},
    ])
    conditional["edges"].extend([
        {"from": "which", "on": "yes", "to": "ok"},
        {"from": "which", "on": "no", "to": "qa"},
        {"from": "ok", "on": "approved", "to": "qa"},
        {"from": "ok", "on": "rejected", "to": "build"},
    ])
    _save_raw(store, conditional)
    changed = copy.deepcopy(conditional)
    changed_condition = next(
        node for node in changed["nodes"] if node["id"] == "which"
    )
    new_test = {"field": "round", "op": "gt", "value": 999}
    changed_condition["test"] = new_test
    preview = env.bundles.preview(_content(pipelines=[changed]))
    item = next(
        change for change in preview.condition_changes
        if change.kind == "condition" and change.node == "which"
    )
    assert item.action == "changed"
    assert item.from_ == conditional_test(conditional, "which")
    assert item.to == conditional_test(changed, "which")

    # Removed condition.
    remove_old = _raw_doc(store, "classic", "c-remove")
    edge(remove_old, "checks", "pass")["to"] = "which"
    remove_old["nodes"].append({
        "id": "which", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": 1},
    })
    remove_old["edges"].extend([
        {"from": "which", "on": "yes", "to": "qa"},
        {"from": "which", "on": "no", "to": "qa"},
    ])
    _save_raw(store, remove_old)
    removed = _raw_doc(store, "classic", "c-remove")
    preview = env.bundles.preview(_content(pipelines=[removed]))
    assert any(
        change.kind == "condition" and change.action == "removed"
        and change.node == "which"
        and change.from_ == conditional_test(remove_old, "which")
        for change in preview.condition_changes
    )

    # Added condition.
    add_old = _raw_doc(store, "classic", "c-add")
    _save_raw(store, add_old)
    added = copy.deepcopy(add_old)
    edge(added, "checks", "pass")["to"] = "which"
    added["nodes"].append({
        "id": "which", "type": "condition",
        "test": {"field": "priority", "op": "in", "value": ["high", "normal"]},
    })
    added["edges"].extend([
        {"from": "which", "on": "yes", "to": "qa"},
        {"from": "which", "on": "no", "to": "qa"},
    ])
    preview = env.bundles.preview(_content(pipelines=[added]))
    assert any(
        change.kind == "condition" and change.action == "added"
        and change.node == "which"
        and change.to is not None
        and change.to.model_dump() == {
            "field": "priority", "op": "in", "value": ["high", "normal"],
        }
        for change in preview.condition_changes
    )


def conditional_test(raw: dict[str, Any], node_id: str) -> Any:
    from factory_graph.api.schema import ConditionTest
    node = next(node for node in raw["nodes"] if node["id"] == node_id)
    return ConditionTest.model_validate(node["test"])


def test_preview_reports_removed_reworded_or_bypassed_questions(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    for edge in old["edges"]:
        if edge["from"] == "plan" and edge["on"] == "ok":
            edge["to"] = "q"
    old["nodes"].append({"id": "q", "type": "question", "text": "sure?"})
    old["edges"].append({"from": "q", "on": "answered", "to": "product"})
    _save_raw(store, old)

    removed = _raw_doc(store)
    preview = env.bundles.preview(_content(pipelines=[removed]))
    assert any(
        change.kind == "question" and change.node == "q"
        and change.action == "removed" and change.from_ == "sure?"
        for change in preview.condition_changes
    )

    reworded = copy.deepcopy(old)
    for node in reworded["nodes"]:
        if node["id"] == "q":
            node["text"] = "really?"
    preview = env.bundles.preview(_content(pipelines=[reworded]))
    changed = next(
        change for change in preview.condition_changes
        if change.kind == "question" and change.node == "q"
        and change.action == "changed"
    )
    assert changed.from_ == "sure?" and changed.to == "really?"

    bypassed = copy.deepcopy(old)
    for edge in bypassed["edges"]:
        if edge["from"] == "plan" and edge["on"] == "ok":
            edge["to"] = "skip"
    bypassed["nodes"].append({
        "id": "skip", "type": "condition",
        "test": {"field": "round", "op": "gt", "value": -1},
    })
    bypassed["edges"].extend([
        {"from": "skip", "on": "yes", "to": "product"},
        {"from": "skip", "on": "no", "to": "q"},
    ])
    preview = env.bundles.preview(_content(pipelines=[bypassed]))
    assert any(
        change.kind == "question" and change.node == "q"
        and change.action == "bypassed" and change.from_ == "sure?"
        for change in preview.condition_changes
    )

    unchanged = copy.deepcopy(old)
    unchanged["name"] = "Otra"
    unchanged["layout"] = {"plan": {"x": 10, "y": 20}}
    preview = env.bundles.preview(_content(pipelines=[unchanged]))
    assert preview.condition_changes == []
    assert preview.lost_controls == []


def test_import_refuses_a_control_placed_before_checks(env: Env) -> None:
    store = env.store
    for control in ("approval", "security"):
        raw = _raw_doc(store)
        for edge in raw["edges"]:
            if edge["from"] == "build" and edge["on"] == "ok":
                edge["to"] = "ctl"
        if control == "approval":
            raw["nodes"].append({"id": "ctl", "type": "approval"})
            outcomes = ("approved", "rejected")
        else:
            raw["nodes"].append({
                "id": "ctl", "type": "agent", "agent": "security",
                "optional": False,
            })
            outcomes = ("accept", "reject")
        raw["edges"].extend([
            {"from": "ctl", "on": outcomes[0], "to": "checks"},
            {"from": "ctl", "on": outcomes[1], "to": "build"},
        ])
        with pytest.raises(Invalid) as caught:
            env.bundles.preview(_content(pipelines=[raw]))
        errors = {
            (issue.code, issue.node_id) for issue in caught.value.issues
            if issue.severity == "error"
        }
        assert ("V6", "ctl") in errors, (control, errors)


def test_preview_reports_removed_renamed_or_reassigned_required_review_nodes(env: Env) -> None:
    store = env.store
    old = store.get_pipeline("classic")[0].model_dump(mode="json", by_alias=True)
    old["id"] = "mine"
    old["name"] = "Mine"
    for node in old["nodes"]:
        if node["id"] in ("qa", "security"):
            node["optional"] = False
    store.save_pipeline(PipelineDoc.model_validate(old))

    def changes(raw: dict[str, Any]) -> set[tuple[str, str, str, bool | None, str | None]]:
        preview = env.bundles.preview(_content(pipelines=[raw]))
        return {
            (item.node, item.action, item.role, item.to, item.new_role)
            for item in preview.optionals
        }

    deleted = copy.deepcopy(old)
    deleted["nodes"] = [node for node in deleted["nodes"] if node["id"] != "security"]
    edges = []
    for edge in deleted["edges"]:
        if edge["from"] == "qa" and edge["on"] == "accept":
            edge = {**edge, "to": "release"}
        if edge["from"] == "security" or edge["to"] == "security":
            continue
        edges.append(edge)
    deleted["edges"] = edges
    assert ("security", "removed", "security", None, None) in changes(deleted)

    renamed = copy.deepcopy(old)
    renames = {"qa": "qa2", "security": "security2"}
    for node in renamed["nodes"]:
        if node["id"] in renames:
            node["id"] = renames[node["id"]]
            node["optional"] = True
    for edge in renamed["edges"]:
        edge["from"] = renames.get(edge["from"], edge["from"])
        edge["to"] = renames.get(edge["to"], edge["to"])
    renamed_entries = {
        (node, action)
        for node, action, _role, _to, _new_role in changes(renamed)
    }
    assert ("qa", "removed") in renamed_entries
    assert ("security", "removed") in renamed_entries

    reassigned = copy.deepcopy(old)
    for node in reassigned["nodes"]:
        if node["id"] == "security":
            node["agent"] = "review"
    assert ("security", "changed", "security", False, "review") in changes(reassigned)


def _edge(raw: dict[str, Any], source: str, outcome: str) -> dict[str, Any]:
    return next(
        item for item in raw["edges"]
        if item["from"] == source and item["on"] == outcome
    )


def _add_approval(
    raw: dict[str, Any], node_id: str, approved: str = "integrate",
) -> None:
    raw["nodes"].append({"id": node_id, "type": "approval"})
    raw["edges"].extend([
        {"from": node_id, "on": "approved", "to": approved},
        {"from": node_id, "on": "rejected", "to": "build"},
    ])


def _add_agent_node(
    raw: dict[str, Any], node_id: str, agent: str,
    accept: str = "integrate", *, optional: bool = False,
) -> None:
    raw["nodes"].append({
        "id": node_id, "type": "agent", "agent": agent, "optional": optional,
    })
    raw["edges"].extend([
        {"from": node_id, "on": "accept", "to": accept},
        {"from": node_id, "on": "reject", "to": "build"},
    ])


def _add_condition(
    raw: dict[str, Any], node_id: str, test: dict[str, Any], yes: str, no: str,
) -> None:
    raw["nodes"].append({"id": node_id, "type": "condition", "test": test})
    raw["edges"].extend([
        {"from": node_id, "on": "yes", "to": yes},
        {"from": node_id, "on": "no", "to": no},
    ])


GLOB = {"field": "changed_files", "op": "any_glob", "value": ["*.py"]}
ALWAYS = {"field": "round", "op": "gt", "value": -1}
NEVER = {"field": "round", "op": "gt", "value": 999}


def _with_default_approval(store: DocStore, pipeline_id: str = "mine") -> dict[str, Any]:
    raw = _raw_doc(store, "default", pipeline_id)
    _edge(raw, "verify", "accept")["to"] = "approve"
    _add_approval(raw, "approve")
    return raw


def test_r1_approval_replaced_by_model_with_new_condition(env: Env) -> None:
    store = env.store
    old = _with_default_approval(store)
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _add_agent_node(new, "extra", "qa")
    _edge(new, "verify", "accept")["to"] = "skip"
    _add_condition(new, "skip", ALWAYS, "extra", "approve")
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert ("approve", "approval") in {
        (item.node, item.control) for item in preview.lost_controls
    }


def test_r1_approval_replaced_by_model_with_existing_condition(env: Env) -> None:
    store = env.store
    old = _with_default_approval(store)
    _edge(old, "verify", "accept")["to"] = "size"
    _add_condition(old, "size", GLOB, "approve", "approve")
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _add_agent_node(new, "extra", "qa")
    _edge(new, "size", "yes")["to"] = "extra"
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert ("approve", "approval") in {
        (item.node, item.control) for item in preview.lost_controls
    }


def test_r2_condition_yes_no_swapped(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _add_approval(old, "ok")
    _edge(old, "verify", "accept")["to"] = "which"
    _add_condition(old, "which", GLOB, "ok", "integrate")
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _edge(new, "which", "yes")["to"] = "integrate"
    _edge(new, "which", "no")["to"] = "ok"
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert ("ok", "approval") in {
        (item.node, item.control) for item in preview.lost_controls
    }
    rewired = {
        (item.exit, item.from_target, item.to_target)
        for item in preview.condition_changes
        if item.action == "rewired" and item.node == "which"
    }
    assert rewired == {("yes", "ok", "integrate"), ("no", "integrate", "ok")}


def test_r2_approval_moved_to_another_existing_condition(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _add_approval(old, "ok")
    _edge(old, "verify", "accept")["to"] = "which"
    _add_condition(old, "which", GLOB, "ok", "late")
    _edge(old, "ok", "approved")["to"] = "late"
    _add_agent_node(old, "extra", "qa")
    _add_condition(old, "late", NEVER, "extra", "integrate")
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _edge(new, "which", "yes")["to"] = "late"
    _edge(new, "late", "yes")["to"] = "ok"
    _edge(new, "ok", "approved")["to"] = "extra"
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert ("ok", "approval") in {
        (item.node, item.control) for item in preview.lost_controls
    }
    assert any(
        item.action == "rewired" and item.node in ("late", "ok")
        for item in preview.condition_changes
    )


def test_r2_agents_behind_condition_exits_swapped(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _add_approval(old, "ok")
    _edge(old, "verify", "accept")["to"] = "which"
    _add_condition(old, "which", GLOB, "qa-a", "qa-b")
    _add_agent_node(old, "qa-a", "qa", "ok")
    _add_agent_node(old, "qa-b", "qa", "integrate")
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _edge(new, "qa-a", "accept")["to"] = "integrate"
    _edge(new, "qa-b", "accept")["to"] = "ok"
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert ("ok", "approval") in {
        (item.node, item.control) for item in preview.lost_controls
    }


def test_r2_conditional_question_skipped(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _add_approval(old, "ok")
    _edge(old, "verify", "accept")["to"] = "which"
    _add_condition(old, "which", GLOB, "ok", "integrate")
    old["nodes"].append({"id": "sure", "type": "question", "text": "Sure?"})
    original = _edge(old, "plan", "ok")
    to = original["to"]
    original["to"] = "early"
    _add_condition(old, "early", {"field": "round", "op": "gt", "value": 5}, to, "sure")
    old["edges"].append({"from": "sure", "on": "answered", "to": to})
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _edge(new, "early", "yes")["to"] = "sure"
    _edge(new, "early", "no")["to"] = to
    preview = env.bundles.preview(_content(pipelines=[new]))
    rewired = {
        (item.exit, item.from_target, item.to_target)
        for item in preview.condition_changes
        if item.action == "rewired" and item.node == "early"
    }
    assert rewired == {("yes", to, "sure"), ("no", "sure", to)}


@pytest.mark.parametrize("role", ["review", "qa", "architect"])
def test_r3_agent_only_role_change_on_conditional_branch(
    env: Env, role: str,
) -> None:
    store = env.store
    mysec = _agent_json(store, "security", id="mysec", name="Mysec", access="read")
    store.save_agent(AgentDoc.model_validate(mysec), base_hash=None)
    old = _raw_doc(store)
    for node in old["nodes"]:
        if node["id"] == "security":
            node["agent"] = "mysec"
    _add_agent_node(old, "r0", "review")
    old["edges"] = [
        item for item in old["edges"]
        if not (item["from"] == "r0" and item["on"] == "accept")
    ]
    target = _edge(old, "checks", "pass")["to"]
    _edge(old, "checks", "pass")["to"] = "r0"
    old["edges"].append({"from": "r0", "on": "accept", "to": "which"})
    _add_condition(old, "which", GLOB, target, "integrate")
    _save_raw(store, old)
    preview = env.bundles.preview(_content(agents=[{**mysec, "role": role}]))
    assert ("mine", "security", "security") in {
        (item.pipeline, item.node, item.control)
        for item in preview.lost_controls
    }
    assert "mine" in preview.route_changes


def test_preview_route_fallback_for_unspecified_semantic_change(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _save_raw(store, old)
    new = copy.deepcopy(old)
    _edge(new, "plan", "ok")["to"] = "architect"
    _edge(new, "architect", "ok")["to"] = "product"
    _edge(new, "product", "ok")["to"] = "design"
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert preview.route_changes == ["mine"]
    assert preview.lost_controls == []
    assert preview.condition_changes == []
    assert preview.approvals == [] and preview.optionals == []


def test_agent_prompt_change_is_not_route_and_in_prompt_changes(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _save_raw(store, old)
    build, digest, _, _ = store.get_agent("build")
    store.save_agent(
        build.model_copy(update={"prompt": "Old instructions"}), base_hash=digest,
    )
    updated = build.model_copy(update={"prompt": "New instructions"}).model_dump(
        mode="json", by_alias=True,
    )
    preview = env.bundles.preview(_content(agents=[updated]))
    assert preview.route_changes == []
    assert any(
        item.agent == "build" and item.action == "changed"
        and item.from_ == "Old instructions" and item.to == "New instructions"
        for item in preview.prompt_changes
    )


def test_agent_access_change_is_not_route_and_in_access(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _save_raw(store, old)
    qa = _agent_json(store, "qa", access="read")
    preview = env.bundles.preview(_content(agents=[qa]))
    assert preview.route_changes == []
    assert any(
        item.agent == "qa" and item.from_ == "verify" and item.to == "read"
        for item in preview.access
    )


def test_agent_skill_selection_change_is_not_route_and_in_skill_changes(env: Env) -> None:
    store = env.store
    store.save_skill("rules", _skill(name="Rules", body="Revisá todo."))
    old = _raw_doc(store)
    _save_raw(store, old)
    qa, digest, _, _ = store.get_agent("qa")
    previous = list(qa.skills)
    updated = qa.model_copy(update={"skills": previous + ["rules"]})
    payload = updated.model_dump(mode="json", by_alias=True)
    preview = env.bundles.preview(_content(agents=[payload]))
    assert preview.route_changes == []
    assert any(
        item.agent == "qa" and item.from_ == previous and item.to == previous + ["rules"]
        for item in preview.skill_changes
    )


def test_agent_skill_text_change_is_not_route_and_in_skills(env: Env) -> None:
    store = env.store
    store.save_skill("rules", _skill(name="Rules", body="Texto viejo."))
    qa, digest, _, _ = store.get_agent("qa")
    store.save_agent(
        qa.model_copy(update={"skills": ["rules"]}), base_hash=digest,
    )
    old = _raw_doc(store)
    _save_raw(store, old)
    new_text = _skill(name="Rules", body="Texto nuevo.")
    preview = env.bundles.preview(_content(skills=[{"id": "rules", "text": new_text}]))
    assert preview.route_changes == []
    assert any(item.id == "rules" and item.text == new_text for item in preview.skills)
    assert any(item.kind == "skill" and item.id == "rules" for item in preview.items)


def test_preview_reports_unreadable_stored_pipeline(env: Env) -> None:
    store = env.store
    old = _raw_doc(store)
    _save_raw(store, old)
    (env.config_dir / "pipelines" / "mine.json").write_text(
        json.dumps({**old, "extra": 1}), encoding="utf-8",
    )
    preview = env.bundles.preview(_content(pipelines=[_raw_doc(store)]))
    assert preview.unreadable_pipelines == ["mine"]


def _decoy_base(store: DocStore) -> dict[str, Any]:
    doc = _raw_doc(store)
    _add_approval(doc, "ok")
    _add_agent_node(doc, "sec2", "security")
    _edge(doc, "verify", "accept")["to"] = "c1"
    _add_condition(doc, "c1", GLOB, "ok", "sec2")
    return doc


def _flow_edit(doc: dict[str, Any]) -> None:
    _edge(doc, "ok", "approved")["to"] = "sec2"


def _route_with_decoy(env: Env, old: dict[str, Any], new: dict[str, Any]) -> Any:
    _save_raw(env.store, old)
    preview = env.bundles.preview(_content(pipelines=[new]))
    assert "mine" in preview.route_changes
    return preview


def test_decoy_added_approval_does_not_hide_route_change(env: Env) -> None:
    old = _decoy_base(env.store)
    new = copy.deepcopy(old)
    _flow_edit(new)
    _edge(new, "sec2", "accept")["to"] = "second"
    _add_approval(new, "second")
    preview = _route_with_decoy(env, old, new)
    assert any(item.node == "second" for item in preview.approvals)


def test_decoy_condition_edit_does_not_hide_route_change(env: Env) -> None:
    old = _decoy_base(env.store)
    new = copy.deepcopy(old)
    _flow_edit(new)
    node = next(item for item in new["nodes"] if item["id"] == "c1")
    node["test"] = {**GLOB, "value": ["*.rs"]}
    preview = _route_with_decoy(env, old, new)
    assert any(item.node == "c1" and item.action == "changed"
               for item in preview.condition_changes)


def test_decoy_question_reword_does_not_hide_route_change(env: Env) -> None:
    old = _decoy_base(env.store)
    original = _edge(old, "plan", "ok")
    to = original["to"]
    original["to"] = "q"
    old["nodes"].append({"id": "q", "type": "question", "text": "¿Seguro?"})
    old["edges"].append({"from": "q", "on": "answered", "to": to})
    new = copy.deepcopy(old)
    _flow_edit(new)
    next(item for item in new["nodes"] if item["id"] == "q")["text"] = "¿En serio?"
    preview = _route_with_decoy(env, old, new)
    assert any(item.node == "q" and item.action == "changed"
               for item in preview.condition_changes)


def test_decoy_optional_change_does_not_hide_route_change(env: Env) -> None:
    old = _decoy_base(env.store)
    new = copy.deepcopy(old)
    _flow_edit(new)
    next(item for item in new["nodes"] if item["id"] == "qa")["optional"] = True
    preview = _route_with_decoy(env, old, new)
    assert any(item.node == "qa" for item in preview.optionals)


def _crossed_controls(doc: dict[str, Any], answers: dict[str, str],
                      roles: dict[str, str]) -> set[str] | None:
    import collections
    out = {(edge["from"], edge["on"]): edge["to"] for edge in doc["edges"]}
    nodes = {node["id"]: node for node in doc["nodes"]}
    members: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for node in doc["nodes"]:
        if node.get("group"):
            members[node["group"]].append(node)
    current = next(node["id"] for node in doc["nodes"] if node["type"] == "checks")
    got: set[str] = set()
    oks = ("pass", "accept", "approved", "ok", "answered")
    for _ in range(60):
        node = nodes[current]
        test_nodes = members.get(current, []) + (
            [node] if node["type"] in ("agent", "approval") else []
        )
        for item in test_nodes:
            kind = "approval" if item["type"] == "approval" else roles.get(item["agent"])
            if kind in ("approval", "review", "qa", "security"):
                got.add(kind)
                got.add("node:" + item["id"])
        if node["type"] in ("integrate", "merge", "report"):
            return got
        outcomes = (
            [answers.get(current, "yes")] if node["type"] == "condition" else list(oks)
        )
        nxt = next((out[current, outcome] for outcome in outcomes if (current, outcome) in out), None)
        if nxt is None:
            return got
        current = nxt
    return None


def _lost_truth(old: dict[str, Any], new: dict[str, Any],
                roles: dict[str, str]) -> set[str] | None:
    import itertools
    conditions = sorted({
        node["id"] for doc in (old, new) for node in doc["nodes"]
        if node["type"] == "condition"
    })
    lost: set[str] = set()
    for values in itertools.product(("yes", "no"), repeat=len(conditions)):
        answers = dict(zip(conditions, values))
        before = _crossed_controls(old, answers, roles)
        after = _crossed_controls(new, answers, roles)
        if before is None or after is None:
            return None
        lost |= before - after
    return lost


def _random_old_pipeline(store: DocStore, rnd: Any) -> dict[str, Any]:
    import random  # noqa: F401
    doc = _raw_doc(store)
    _add_approval(doc, "ok")
    _add_agent_node(doc, "sec2", "security")
    tests = [
        {"field": "changed_files", "op": "any_glob", "value": [glob]}
        for glob in ("*.py", "auth/*", "docs/*")
    ]
    _edge(doc, "verify", "accept")["to"] = "c1"
    yes = rnd.choice(["ok", "c2"])
    no = rnd.choice(["ok", "integrate", "sec2", "c2"])
    _add_condition(doc, "c1", tests[0], yes, no)
    yes2 = rnd.choice(["ok", "sec2", "integrate"])
    no2 = rnd.choice(["ok", "sec2", "integrate"])
    _add_condition(doc, "c2", tests[1], yes2, no2)
    _edge(doc, "ok", "approved")["to"] = rnd.choice(["integrate", "sec2"])
    return doc


def _add_listed_decoy(
    doc: dict[str, Any], rnd: Any, agents: dict[str, Any],
    validate: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    choices = ["approval", "condition", "optional"]
    rnd.shuffle(choices)
    for kind in choices:
        candidate = copy.deepcopy(doc)
        if kind == "approval":
            edge = next(
                (item for item in candidate["edges"]
                 if item["from"] == "ok" and item["on"] == "approved"),
                None,
            )
            if edge is None or edge["to"] in ("decoy-ok", "build"):
                continue
            target = edge["to"]
            edge["to"] = "decoy-ok"
            candidate["nodes"].append({"id": "decoy-ok", "type": "approval"})
            candidate["edges"].extend([
                {"from": "decoy-ok", "on": "approved", "to": target},
                {"from": "decoy-ok", "on": "rejected", "to": "build"},
            ])
        elif kind == "condition":
            conditions = [
                item for item in candidate["nodes"] if item["type"] == "condition"
            ]
            if not conditions:
                continue
            node = rnd.choice(conditions)
            if node["test"]["op"] != "any_glob":
                continue
            node["test"] = {
                **node["test"], "value": [*node["test"]["value"], "decoy/*"],
            }
        else:
            node = next(
                (item for item in candidate["nodes"] if item["id"] == "qa"), None,
            )
            if node is None:
                continue
            node["optional"] = not node["optional"]
        if any(issue.severity == "error" for issue in validate(candidate, agents)):
            continue
        return candidate, kind
    return None, None


def _listed_decoy(preview: Any, pipeline_id: str = "mine") -> bool:
    return bool(
        any(item.pipeline == pipeline_id for item in preview.approvals)
        or any(item.pipeline == pipeline_id for item in preview.optionals)
        or any(item.pipeline == pipeline_id for item in preview.condition_changes)
    )


def test_import_preview_property_no_silent_semantic_edits(env: Env) -> None:
    import random
    from factory_graph import pipeline as pm

    store = env.store
    agents = store.effective_agents()
    roles = {agent_id: agent.role for agent_id, agent in agents.items()}
    seeds = (7, 19)
    per_seed = 150
    edits = 0
    changed_edits = 0
    for decoy_mode in (False, True):
        for seed in seeds:
            rnd = random.Random(seed)
            count = 0
            while count < per_seed:
                old = _random_old_pipeline(store, rnd)
                if any(issue.severity == "error" for issue in pm.validate(old, agents)):
                    continue
                new = copy.deepcopy(old)
                movable = [
                    edge for edge in new["edges"]
                    if (edge["from"], edge["on"]) in {
                        ("c1", "yes"), ("c1", "no"), ("c2", "yes"), ("c2", "no"),
                        ("ok", "approved"), ("sec2", "accept"), ("verify", "accept"),
                    }
                ]
                for edge in rnd.sample(movable, rnd.choice([1, 2, 2, 3])):
                    edge["to"] = rnd.choice(["ok", "sec2", "integrate", "c1", "c2"])
                if new["edges"] == old["edges"]:
                    continue
                if any(issue.severity == "error" for issue in pm.validate(new, agents)):
                    continue
                truth = _lost_truth(old, new, roles)
                if truth is None:
                    continue
                decoy = None
                if decoy_mode:
                    new, decoy = _add_listed_decoy(new, rnd, agents, pm.validate)
                    if new is None:
                        continue
                    if any(issue.severity == "error" for issue in pm.validate(new, agents)):
                        continue
                _save_raw(store, old)
                preview = env.bundles.preview(_content(pipelines=[new]))
                assert "mine" in preview.route_changes, (
                    f"seed={seed} decoy={decoy}: flow change missing from "
                    f"route_changes; old={old['edges']} new={new['edges']}"
                )
                if decoy_mode:
                    assert _listed_decoy(preview), (
                        f"seed={seed}: decoy {decoy} was not listed"
                    )
                edits += 1
                count += 1
                if old["edges"] != new["edges"]:
                    changed_edits += 1
    assert edits >= 500 and changed_edits >= 500

    rnd = random.Random(101)
    while True:
        old = _random_old_pipeline(store, rnd)
        if not any(issue.severity == "error" for issue in pm.validate(old, agents)):
            break
    _save_raw(store, old)
    layout = copy.deepcopy(old)
    layout["layout"] = {"plan": {"x": 10, "y": 20.5}}
    named = copy.deepcopy(old)
    named["name"] = "Otro nombre"
    for candidate in (old, layout, named):
        preview = env.bundles.preview(_content(pipelines=[candidate]))
        assert preview.route_changes == []
        assert preview.lost_controls == []
        assert preview.condition_changes == []
        assert preview.approvals == []
        assert preview.optionals == []
        assert preview.prompt_changes == []
        assert preview.skill_changes == []
        assert preview.access == []
        assert preview.models == []
        assert preview.escalations == []
        assert preview.unreadable_pipelines == []


def test_imported_agent_with_legacy_look_and_personality_maps_description(env: Env) -> None:
    store = env.store
    legacy = _agent_json(store, "build")
    legacy.pop("description")
    legacy["look"] = {
        "head": "square", "hair": "short", "gear": "helmet", "shirt": "plain",
        "face": "smile", "skin": 2, "hairColor": 1, "colorA": 5, "colorB": 9,
    }
    legacy["personality"] = "Implementa y arregla el código."
    content = _content(agents=[legacy])

    preview = env.bundles.preview(content)
    assert _errors(preview.issues) == []
    env.bundles.apply(content, preview.preview_hash)
    got, _digest, builtin, issues = store.get_agent("build")
    assert builtin and _errors(issues) == []
    assert got.description == "Implementa y arregla el código."
    stored = json.loads((env.config_dir / "agents" / "build.json").read_text(encoding="utf-8"))
    assert stored["description"] == "Implementa y arregla el código."
    assert "look" not in stored and "personality" not in stored


def test_imported_legacy_builtin_agent_migrates_old_name_and_description(env: Env) -> None:
    store = env.store
    legacy = _agent_json(store, "build")
    legacy["name"] = "Tano"
    legacy.pop("description")
    legacy["personality"] = "Le gusta ver el código funcionando y lo arregla sin vueltas."
    legacy["look"] = {"head": "square", "hair": "short", "gear": "helmet", "shirt": "stripes",
                      "face": "moustache", "skin": 2, "hairColor": 1, "colorA": 5, "colorB": 9}
    content = _content(agents=[legacy])
    preview = env.bundles.preview(content)
    assert _errors(preview.issues) == []
    items = {(item.kind, item.id): item for item in preview.items}
    assert items[("agent", "build")].name == "Builder"
    env.bundles.apply(content, preview.preview_hash)
    got, _digest, builtin, issues = store.get_agent("build")
    assert builtin and _errors(issues) == []
    assert got.name == "Builder"
    assert got.description == "Implementa los cambios en el código y corrige lo que rechazan las revisiones."
