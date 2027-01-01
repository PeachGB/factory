from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from factory_graph import agents as agents_module
from factory_graph import config as config_module
from factory_graph import docstore, pipeline
from factory_graph.api.schema import (
    AgentDoc,
    PipelineDoc,
    ProjectDoc,
)
from factory_graph.docstore import (
    BuiltIn,
    Conflict,
    DocStore,
    InUse,
    Invalid,
    NotFound,
    instructions,
)


@dataclass
class Env:
    base: Path
    config_dir: Path
    holder: dict[str, Any]
    store: DocStore

    @property
    def cfg(self):
        return self.holder["cfg"]

    def set_cfg(self, cfg) -> None:
        self.holder["cfg"] = cfg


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
    holder: dict[str, Any] = {"cfg": cfg}
    store = DocStore(config_root / "factory-graph", lambda: holder["cfg"])
    return Env(base=base, config_dir=config_root / "factory-graph", holder=holder, store=store)


def _raw_pipeline(name: str) -> dict[str, Any]:
    text = (
        resources.files("factory_graph")
        .joinpath("builtin", "pipelines", f"{name}.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


def _custom_pipeline(store: DocStore, name: str, doc_id: str) -> PipelineDoc:
    doc = store.get_pipeline(name)[0]
    return doc.model_copy(update={"id": doc_id, "name": doc_id.title()})


def _skill_text(name: str = "Git", description: str = "Ayuda con git", body: str = "Usá ramas.") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "license: MIT\n"
        "---\n\n"
        f"{body}\n"
    )


def _custom_agent(store: DocStore, base_id: str, new_id: str, **updates: Any) -> AgentDoc:
    doc = store.get_agent(base_id)[0]
    values = {"id": new_id, "name": new_id.title()}
    values.update(updates)
    return doc.model_copy(update=values)


def _errors(issues) -> list:
    return [issue for issue in issues if issue.severity == "error"]


def _warnings(issues) -> list:
    return [issue for issue in issues if issue.severity == "warning"]


def test_permissions_lock_and_pipeline_roundtrip(env: Env) -> None:
    store = env.store
    doc = _custom_pipeline(store, "default", "custom")
    digest, warnings = store.save_pipeline(doc)
    assert warnings == [] or all(i.severity == "warning" for i in warnings)

    path = env.config_dir / "pipelines" / "custom.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    lock = env.config_dir / "locks" / "docs.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock.parent.stat().st_mode) == 0o700

    assert digest == docstore.document_hash(doc)
    assert digest == hashlib.sha256(
        pipeline.canonical_json(doc.model_dump(mode="json", by_alias=True)).encode()
    ).hexdigest()

    got, got_hash, builtin, issues = store.get_pipeline("custom")
    assert got == doc and got_hash == digest and not builtin and _errors(issues) == []
    rows = {row.id: row for row in store.list_pipelines()}
    assert rows["custom"].hash == digest and not rows["custom"].builtin
    assert rows["default"].builtin
    assert set(rows) >= {"classic", "default", "devops", "research", "custom"}

    with pytest.raises(NotFound):
        store.get_pipeline("missing")

    with pytest.raises(BuiltIn):
        store.save_pipeline(_custom_pipeline(store, "default", "default"))


def test_pipeline_save_conflict_errors_and_delete(env: Env) -> None:
    store = env.store
    doc = _custom_pipeline(store, "default", "custom")
    digest, _ = store.save_pipeline(doc)

    with pytest.raises(Conflict):
        store.save_pipeline(doc.model_copy(update={"name": "Again"}))
    with pytest.raises(Conflict):
        store.save_pipeline(doc, base_hash="0" * 64)
    updated = doc.model_copy(update={"name": "New name"})
    new_hash, warnings = store.save_pipeline(updated, base_hash=digest)
    assert new_hash != digest
    assert all(issue.severity == "warning" for issue in warnings)

    raw = _raw_pipeline("classic")
    raw["id"] = "broken-pipe"
    raw["edges"] = [e for e in raw["edges"] if not (e["from"] == "plan" and e["on"] == "ok")]
    broken = PipelineDoc.model_validate(raw)
    with pytest.raises(Invalid) as exc:
        store.save_pipeline(broken)
    assert any(issue.code == "V3" for issue in exc.value.issues)
    assert all(issue.severity == "error" for issue in _errors(exc.value.issues))
    assert any("Falta" in issue.message or "arista" in issue.message for issue in exc.value.issues)

    with pytest.raises(BuiltIn):
        store.delete_pipeline("classic")
    with pytest.raises(NotFound):
        store.delete_pipeline("missing")
    store.delete_pipeline("custom")
    with pytest.raises(NotFound):
        store.get_pipeline("custom")


def test_pipeline_delete_is_in_use_by_default_and_project(env: Env) -> None:
    store = env.store
    doc = _custom_pipeline(store, "default", "mine")
    store.save_pipeline(doc)
    cfg = env.cfg
    dp = cfg.default_pipelines
    env.set_cfg(
        cfg.__class__(
            providers=cfg.providers,
            harness=cfg.harness,
            harnesses=cfg.harnesses,
            roles=cfg.roles,
            sandbox=cfg.sandbox,
            limits=cfg.limits,
            git=cfg.git,
            repos=cfg.repos,
            service=cfg.service,
            default_pipelines=dp.__class__(work="mine", research=dp.research, merge=dp.merge),
        )
    )
    with pytest.raises(InUse) as exc:
        store.delete_pipeline("mine")
    assert exc.value.users == ["default_pipelines.work"]

    env.set_cfg(cfg)
    project = ProjectDoc(
        schema=1,
        id="proj",
        name="Proj",
        repo=str(env.base / "repo"),
        mode="manual",
        checks=[],
        extra_ro_paths=[],
        integration_branch="factory/integration",
        target_branch="main",
        pipeline="mine",
        research_pipeline="research",
        devops_pipeline="devops",
        try_network=False,
    )
    store.write_json_unlocked("projects", "proj", project)
    with pytest.raises(InUse) as exc:
        store.delete_pipeline("mine")
    assert exc.value.users == ["proj"]
    store._delete_json_unlocked("projects", "proj")
    store.delete_pipeline("mine")


def test_subdivide_builtin_is_reserved_listed_and_in_use(env: Env) -> None:
    store = env.store
    rows = {row.id: row for row in store.list_pipelines()}
    assert rows["subdivide"].builtin
    assert rows["subdivide"].kind == "subdivide"
    assert _errors(rows["subdivide"].issues) == []

    with pytest.raises(BuiltIn):
        store.save_pipeline(_custom_pipeline(store, "subdivide", "subdivide"))
    with pytest.raises(BuiltIn):
        store.delete_pipeline("subdivide")

    doc = _custom_pipeline(store, "subdivide", "mine-split")
    digest, _ = store.save_pipeline(doc)
    assert digest == docstore.document_hash(doc)
    cfg = env.cfg
    dp = cfg.default_pipelines
    env.set_cfg(
        cfg.__class__(
            providers=cfg.providers,
            harness=cfg.harness,
            harnesses=cfg.harnesses,
            roles=cfg.roles,
            sandbox=cfg.sandbox,
            limits=cfg.limits,
            git=cfg.git,
            repos=cfg.repos,
            service=cfg.service,
            default_pipelines=dp.__class__(
                work=dp.work, research=dp.research, merge=dp.merge,
                subdivide="mine-split",
            ),
        )
    )
    with pytest.raises(InUse) as exc:
        store.delete_pipeline("mine-split")
    assert exc.value.users == ["default_pipelines.subdivide"]

    env.set_cfg(cfg)
    project = ProjectDoc(
        schema=1,
        id="proj",
        name="Proj",
        repo=str(env.base / "repo"),
        mode="manual",
        checks=[],
        extra_ro_paths=[],
        integration_branch="factory/integration",
        target_branch="main",
        pipeline="default",
        research_pipeline="research",
        devops_pipeline="devops",
        subdivide_pipeline="mine-split",
        try_network=False,
    )
    store.write_json_unlocked("projects", "proj", project)
    with pytest.raises(InUse) as exc:
        store.delete_pipeline("mine-split")
    assert exc.value.users == ["proj"]
    store._delete_json_unlocked("projects", "proj")
    store.delete_pipeline("mine-split")


def test_agents_builtin_override_delete_and_restore(env: Env) -> None:
    store = env.store
    rows = {row.id: row for row in store.list_agents()}
    assert len(rows) == 17
    assert rows["build"].builtin and not rows["build"].modified
    original, original_hash, builtin, issues = store.get_agent("build")
    assert builtin and _errors(issues) == []

    changed = original.model_copy(update={"name": "Builder Nuevo", "prompt": "Hacé el trabajo."})
    new_hash, warnings = store.save_agent(changed, base_hash=original_hash)
    assert new_hash == docstore.document_hash(changed)
    assert all(issue.severity == "warning" for issue in warnings)
    path = env.config_dir / "agents" / "build.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    rows = {row.id: row for row in store.list_agents()}
    assert rows["build"].builtin and rows["build"].modified and rows["build"].name == "Builder Nuevo"

    with pytest.raises(Conflict):
        store.save_agent(changed, base_hash=original_hash)
    with pytest.raises(Conflict):
        store.save_agent(changed)

    store.delete_agent("build")
    restored, restored_hash, _, _ = store.get_agent("build")
    assert restored == original and restored_hash == original_hash
    rows = {row.id: row for row in store.list_agents()}
    assert rows["build"].builtin and not rows["build"].modified
    with pytest.raises(BuiltIn):
        store.delete_agent("chat")


def test_agent_save_validation_and_in_use(env: Env) -> None:
    store = env.store
    base = store.get_agent("product")[0]
    with pytest.raises(Invalid) as exc:
        store.save_agent(_custom_agent(store, "product", "above", access="write"))
    assert any(issue.code == "A1" for issue in _errors(exc.value.issues))
    assert all(not issue.message.startswith("The ") for issue in exc.value.issues)

    with pytest.raises(Invalid) as exc:
        store.save_agent(_custom_agent(store, "product", "provider", models=["nope/model"]))
    assert any(issue.code == "A3" for issue in _errors(exc.value.issues))

    with pytest.raises(Invalid) as exc:
        store.save_agent(
            base.model_copy(update={"role": "qa"}),
            base_hash=store.get_agent("product")[1],
        )
    assert any(issue.code == "A6" for issue in _errors(exc.value.issues))

    build, build_hash, _, _ = store.get_agent("build")
    with pytest.raises(Invalid) as exc:
        store.save_agent(build.model_copy(update={"access": "read"}), base_hash=build_hash)
    assert all(issue.severity == "error" for issue in exc.value.issues)
    assert any(issue.code in ("V4", "V10") for issue in exc.value.issues)

    helper = _custom_agent(store, "qa", "helper")
    helper_hash, _ = store.save_agent(helper)
    rows = {row.id: row for row in store.list_agents()}
    assert not rows["helper"].builtin and not rows["helper"].modified
    with pytest.raises(Conflict):
        store.save_agent(helper)

    doc = _custom_pipeline(store, "default", "mine")
    raw = doc.model_dump(mode="json", by_alias=True)
    for node in raw["nodes"]:
        if node["id"] == "qa":
            node["agent"] = "helper"
    doc = PipelineDoc.model_validate(raw)
    store.save_pipeline(doc)
    with pytest.raises(InUse) as exc:
        store.delete_agent("helper")
    assert exc.value.users == ["mine"]
    replacement = _custom_pipeline(store, "default", "mine")
    doc_hash = store.get_pipeline("mine")[1]
    store.save_pipeline(replacement, base_hash=doc_hash)
    store.delete_pipeline("mine")
    store.delete_agent("helper")
    with pytest.raises(NotFound):
        store.get_agent("helper")
    with pytest.raises(NotFound):
        store.delete_agent("helper")
    assert helper_hash == docstore.document_hash(helper)


def test_live_agent_and_instructions(env: Env) -> None:
    store = env.store
    doc = store.get_agent("build")[0]
    frozen = doc.model_copy(
        update={
            "models": ["claude-code/opus"],
            "escalation": ["claude-code/opus"],
            "escalate_after": 5,
            "effort": "medium",
            "timeout_s": 60,
            "max_turns": 10,
            "name": "Frozen name",
            "access": "read",
            "prompt": "Frozen prompt.",
        }
    )
    current = doc.model_copy(
        update={
            "models": ["opencode-go/glm-5.3", "claude-code/sonnet"],
            "escalation": ["claude-code/opus", "opencode-go/step-5"],
            "escalate_after": 3,
            "effort": "low",
            "timeout_s": 120,
            "max_turns": 20,
            "name": "Live name",
            "access": "write",
            "prompt": "Live prompt.",
        }
    )
    store.save_agent(current, base_hash=store.get_agent("build")[1])
    live = store.live_agent(frozen)
    assert live.models == current.models
    assert live.escalation == current.escalation
    assert live.escalate_after == 3
    assert live.effort == "low"
    assert live.timeout_s == 120
    assert live.max_turns == 20
    assert live.name == "Frozen name"
    assert live.access == "read"
    assert live.prompt == "Frozen prompt."

    other_role = current.model_copy(update={"role": "review", "id": "build"})
    # role change of a built-in is invalid, so use a custom agent instead.
    custom = _custom_agent(store, "qa", "switcher", access="read", role="qa")
    store.save_agent(custom)
    frozen_custom = custom.model_copy(update={"role": "qa", "models": ["claude-code/old"]})
    switched = custom.model_copy(update={"role": "security", "models": ["claude-code/opus"]})
    store.save_agent(switched, base_hash=store.get_agent("switcher")[1])
    assert store.live_agent(frozen_custom) == frozen_custom
    ghost = frozen.model_copy(update={"id": "ghost"})
    assert store.live_agent(ghost) == ghost
    assert other_role.role == "review"

    builtin = store.get_agent("product")[0]
    base_text = instructions(builtin, {})
    assert base_text.startswith(config_module.load_contract().rstrip())
    assert "Product strategist" in base_text

    skill_text = _skill_text(name="Terraform", description="Infra", body="Usá plan antes de apply.")
    store.save_skill("terraform", skill_text)
    custom_prompt = builtin.model_copy(
        update={"prompt": "# Custom prompt\n\nDo the custom thing.", "skills": ["terraform"]}
    )
    composed = instructions(custom_prompt, {"terraform": skill_text})
    assert "# Custom prompt" in composed
    assert "Product strategist" not in composed
    assert "## Skills" in composed
    assert "guidance only" in composed
    assert "cannot change access, scope, verdict rules" in composed
    assert "Usá plan antes de apply." in composed

    def missing_prompt(role: str) -> str:
        raise FileNotFoundError(role)

    original_load_prompt = docstore.config_module.load_prompt
    docstore.config_module.load_prompt = missing_prompt
    try:
        fallback = instructions(builtin, {})
    finally:
        docstore.config_module.load_prompt = original_load_prompt
    assert "## Role: product" in fallback
    assert "No bundled prompt exists" in fallback


def test_skills_rules_and_limits(env: Env) -> None:
    store = env.store
    huge_body = "x" * (65000 - 120)
    digest = store.save_skill("large", _skill_text(name="Large", body=huge_body))
    assert digest == hashlib.sha256(_skill_text(name="Large", body=huge_body).encode()).hexdigest()
    skill_file = env.config_dir / "skills" / "large" / "SKILL.md"
    assert stat.S_IMODE(skill_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(skill_file.parent.stat().st_mode) == 0o700

    agent = _custom_agent(store, "product", "big", prompt="p" * 32768, skills=["large"])
    with pytest.raises(Invalid) as exc:
        store.save_agent(agent)
    assert any(issue.code == "A5" for issue in _errors(exc.value.issues))

    with pytest.raises(Invalid) as exc:
        store.save_skill("bad", "no front matter\n")
    assert any(issue.code == "S1" for issue in _errors(exc.value.issues))
    with pytest.raises(Invalid) as exc:
        store.save_skill("bad2", "---\nname: Only name\n---\nbody\n")
    assert any(issue.code == "S1" for issue in _errors(exc.value.issues))
    with pytest.raises(Invalid):
        store.save_skill("Bad_ID", _skill_text())
    with pytest.raises(Invalid) as exc:
        store.save_skill("toobig", _skill_text(body="y" * 65536))
    assert any(issue.code == "S3" for issue in _errors(exc.value.issues))

    text = _skill_text(name="Git", description="Ayuda con git")
    store.save_skill("git", text)
    rows = {row.id: row for row in store.list_skills()}
    assert rows["git"].name == "Git"
    assert rows["git"].description == "Ayuda con git"
    assert rows["git"].hash == docstore.skill_hash(text)
    got = store.get_skill("git")
    assert got.text == text and got.hash == docstore.skill_hash(text)
    assert got.origin

    skilled = _custom_agent(store, "product", "skilled", skills=["git"])
    store.save_agent(skilled)
    with pytest.raises(InUse) as exc:
        store.delete_skill("git")
    assert exc.value.users == ["skilled"]
    with pytest.raises(NotFound):
        store.get_skill("missing")
    with pytest.raises(NotFound):
        store.get_skill("../escape")
    store.delete_agent("skilled")
    store.delete_skill("git")
    with pytest.raises(NotFound):
        store.get_skill("git")
    with pytest.raises(NotFound):
        store.delete_skill("git")


def test_skill_save_checks_total_instructions_of_agents(env: Env) -> None:
    store = env.store
    small = _skill_text(name="Small", body="corto")
    store.save_skill("s1", small)
    agent = _custom_agent(store, "product", "reader", prompt="p" * 32768, skills=["s1"])
    store.save_agent(agent)
    large = _skill_text(name="Small", body="x" * 65000)
    with pytest.raises(Invalid) as exc:
        store.save_skill("s1", large)
    assert any(issue.code == "A5" for issue in _errors(exc.value.issues))


def test_bundle_for_uses_only_used_agents_and_skills(env: Env) -> None:
    store = env.store
    skill_text = _skill_text(name="Research", description="Guía")
    store.save_skill("guide", skill_text)
    researcher, hash0, _, _ = store.get_agent("researcher")
    changed = researcher.model_copy(update={"skills": ["guide"], "prompt": "Investigá."})
    store.save_agent(changed, base_hash=hash0)

    digest, packed = store.bundle_for("research")
    assert set(packed) == {"pipeline", "agents", "skills"}
    assert set(packed["agents"]) == {"researcher"}
    assert set(packed["skills"]) == {"guide"}
    assert "layout" not in packed["pipeline"]
    assert digest == pipeline.bundle_hash(packed)

    raw = _raw_pipeline("research")
    raw["id"] = "ghost-pipe"
    raw["nodes"][0]["agent"] = "ghost"
    store.write_json_unlocked("pipelines", "ghost-pipe", PipelineDoc.model_validate(raw))
    with pytest.raises(Invalid) as exc:
        store.bundle_for("ghost-pipe")
    assert any(issue.severity == "error" for issue in exc.value.issues)
    assert any("ghost" in issue.message for issue in exc.value.issues)

    with pytest.raises(NotFound):
        store.bundle_for("missing")


def test_broken_documents_are_listed_and_do_not_stop_reads(env: Env, tmp_path: Path) -> None:
    store = env.store
    agents_dir = env.config_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = tmp_path / "outside.json"
    target.write_text(
        store.get_agent("product")[0].model_dump_json(by_alias=True), encoding="utf-8"
    )
    os.symlink(target, agents_dir / "evil.json")

    valid_agent = store.get_agent("product")[0]
    other_id = valid_agent.model_copy(update={"id": "bar", "name": "Bar"})
    (agents_dir / "foo.json").write_text(other_id.model_dump_json(by_alias=True), encoding="utf-8")

    (agents_dir / "huge.json").write_text("{" + " " * (1024 * 1024 + 10) + "}", encoding="utf-8")
    (agents_dir / "dup.json").write_text('{"schema":1,"schema":1}', encoding="utf-8")
    (agents_dir / "notfile.json").mkdir()

    rows = {row.id: row for row in store.list_agents()}
    assert rows["evil"].issues and any("enlace" in i.message for i in rows["evil"].issues)
    assert rows["foo"].issues and any(i.code == "D5" for i in rows["foo"].issues)
    assert rows["huge"].issues and any("1 MiB" in i.message for i in rows["huge"].issues)
    assert rows["dup"].issues and any("repetida" in i.message for i in rows["dup"].issues)
    assert rows["notfile"].issues
    assert rows["product"].issues == []

    with pytest.raises(Invalid):
        store.get_agent("evil")
    with pytest.raises(Invalid):
        store.get_agent("foo")
    with pytest.raises(NotFound):
        store.get_agent("bar")
    with pytest.raises(NotFound):
        store.get_agent("../outside")
    with pytest.raises(NotFound):
        store.get_pipeline("../../etc/passwd")

    # A broken skill is skipped by list/get without stopping valid skills.
    store.save_skill("good", _skill_text())
    bad_dir = env.config_dir / "skills" / "bad"
    bad_dir.mkdir(parents=True, mode=0o700)
    os.symlink(target, bad_dir / "SKILL.md")
    big_dir = env.config_dir / "skills" / "big"
    big_dir.mkdir(parents=True, mode=0o700)
    (big_dir / "SKILL.md").write_text(_skill_text(body="z" * 70000), encoding="utf-8")
    rows = {row.id: row for row in store.list_skills()}
    assert set(rows) == {"good"}
    with pytest.raises(Invalid):
        store.get_skill("bad")
    with pytest.raises(Invalid):
        store.get_skill("big")


def test_concurrent_save_with_same_base_hash_one_wins(env: Env) -> None:
    doc = _custom_pipeline(env.store, "default", "race")
    digest, _ = env.store.save_pipeline(doc)
    barrier = threading.Barrier(2)
    results: list[tuple[str, Any]] = []

    def worker(name: str) -> None:
        store = DocStore(env.config_dir, lambda: env.cfg)
        candidate = doc.model_copy(update={"name": name})
        barrier.wait(timeout=5)
        try:
            results.append((name, store.save_pipeline(candidate, base_hash=digest)))
        except Exception as exc:  # noqa: BLE001 - collected for assertions
            results.append((name, exc))

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(results) == 2
    successes = [(name, value) for name, value in results if isinstance(value, tuple)]
    conflicts = [(name, value) for name, value in results if isinstance(value, Conflict)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    winner, (winner_hash, _issues) = successes[0]
    final, final_hash, _, _ = env.store.get_pipeline("race")
    assert final.name == winner
    assert final_hash == winner_hash


def test_writing_tightens_an_existing_group_writable_config_dir(env: Env) -> None:
    config_dir = env.config_dir
    config_dir.mkdir(parents=True, exist_ok=True)
    config_dir.chmod(0o775)
    doc = _custom_pipeline(env.store, "default", "tightened")
    env.store.save_pipeline(doc)
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700


def test_saved_agent_with_legacy_look_and_personality_still_loads(env: Env) -> None:
    legacy = {
        "schema": 1,
        "id": "legacy-build",
        "name": "Legacy Builder",
        "role": "build",
        "look": {
            "head": "round", "hair": "short", "gear": "helmet", "shirt": "plain",
            "face": "smile", "skin": 1, "hairColor": 0, "colorA": 2, "colorB": 3,
        },
        "personality": "Arregla lo que falla sin vueltas.",
        "prompt": None,
        "models": ["opencode-go/model-a"],
        "escalation": [],
        "escalate_after": 2,
        "effort": None,
        "access": "write",
        "timeout_s": 3600,
        "max_turns": 150,
        "skills": [],
    }
    agents_dir = env.config_dir / "agents"
    agents_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = agents_dir / "legacy-build.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    path.chmod(0o600)

    doc, _digest, builtin, issues = env.store.get_agent("legacy-build")
    assert doc.description == "Arregla lo que falla sin vueltas."
    assert not hasattr(doc, "look")
    assert builtin is False and _errors(issues) == []
    rows = {row.id: row for row in env.store.list_agents()}
    assert rows["legacy-build"].name == "Legacy Builder"
    assert _errors(rows["legacy-build"].issues) == []
    assert env.store.effective_agents()["legacy-build"].description == doc.description


def test_saved_legacy_builtin_override_migrates_old_name_and_description(env: Env) -> None:
    legacy = {
        "schema": 1, "id": "build", "name": "Tano", "role": "build",
        "look": {"head": "square", "hair": "short", "gear": "helmet", "shirt": "stripes",
                 "face": "moustache", "skin": 2, "hairColor": 1, "colorA": 5, "colorB": 9},
        "personality": "Le gusta ver el código funcionando y lo arregla sin vueltas.",
        "prompt": None, "models": ["opencode-go/model-a"], "escalation": [],
        "escalate_after": 2, "effort": None, "access": "write",
        "timeout_s": 3600, "max_turns": 150, "skills": [],
    }
    agents_dir = env.config_dir / "agents"
    agents_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = agents_dir / "build.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    path.chmod(0o600)
    doc, _digest, builtin, issues = env.store.get_agent("build")
    assert builtin and _errors(issues) == []
    assert doc.name == "Builder"
    assert doc.description == "Implementa los cambios en el código y corrige lo que rechazan las revisiones."
    assert env.store.list_agents()
    row = next(row for row in env.store.list_agents() if row.id == "build")
    assert row.name == "Builder"
