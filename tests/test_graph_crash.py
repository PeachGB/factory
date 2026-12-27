from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langgraph.types import Command

import factory_graph.graph as graph_mod
from factory_graph.contracts import IntegrationResult, WorkspaceInfo
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.graph import outcome, pending_question, thread_config
from test_graph import (
    Env,
    Session,
    build_callback,
    make_env,
    plan_output,
    requests_for,
    rr,
)

ALL_ROLES = ["product", "architect", "design", "qa", "security", "release"]


class Crash(BaseException):
    pass


class TrackingWorkspace:
    def __init__(self, inner: FakeWorkspace) -> None:
        self.inner = inner
        self.integration_transitions: list[str] = []
        self.commit_trees: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def integrate(self, ws: WorkspaceInfo) -> IntegrationResult:
        before = self.inner._integration_tip
        result = self.inner.integrate(ws)
        after = self.inner._integration_tip
        if result.status == "integrated" and after != before:
            self.integration_transitions.append(str(result.sha))
        return result

    def commit(self, ws: WorkspaceInfo, message: str, expected_tree: str) -> str:
        self.commit_trees.append(expected_tree)
        return self.inner.commit(ws, message, expected_tree)


def _all_role_env(tmp_path: Path, name: str, *, merge_results: list[Any] | None = None) -> tuple[Env, TrackingWorkspace]:
    ws = FakeWorkspace(tmp_path / name, merge_results=merge_results or [])
    env = make_env(tmp_path, workspace=ws)
    tracker = TrackingWorkspace(ws)
    env.deps = replace(env.deps, workspace=tracker)
    plan_cb = lambda r: rr(r, plan_output(ALL_ROLES), text="plan")
    env.harness.script[("lead", 0)] = plan_cb
    env.harness.script[("lead", 1)] = plan_cb
    build_cb = build_callback(ws, once=True)
    env.harness.script[("build", 0)] = build_cb
    env.harness.script[("build", 1)] = build_cb
    return env, tracker


def _session(tmp_path: Path, env: Env, name: str) -> Session:
    return Session(
        tmp_path,
        env,
        repo=tmp_path / "repo",
        checks=["pytest"],
        db_name=f"{name}.db",
    )


def _baseline(tmp_path: Path) -> tuple[tuple[str, str], dict[str, set[str]]]:
    env, _tracker = _all_role_env(tmp_path, "baseline-ws")
    session = _session(tmp_path, env, "baseline")
    session.start()
    result = session.result()
    assert result is not None and result[0] == "integrated"
    ids: dict[str, set[str]] = {}
    for request in env.harness.requests:
        ids.setdefault(request.role, set()).add(request.session_id)
    session.close()
    return result, ids


def _assert_crash_result(
    session: Session,
    tracker: TrackingWorkspace,
    env: Env,
    baseline_outcome: tuple[str, str],
    baseline_ids: dict[str, set[str]],
    target: str,
) -> None:
    assert session.pending() is None
    result = session.result()
    assert result == baseline_outcome
    assert result is not None and result[0] == "integrated"
    assert tracker.integration_transitions == [result[1]]
    values = session.values()
    approved = values["approved_tree"]
    assert approved
    assert tracker.commit_trees
    assert all(tree == approved for tree in tracker.commit_trees)
    for role, entry in values["verdicts"].items():
        if entry["verdict"]["verdict"] == "accept":
            assert entry["tree"] == approved, role
    runs = values["result"]["runs"]
    run_ids = [run["session_id"] for run in runs]
    assert len(run_ids) == len(set(run_ids))
    assert set(run_ids) == {request.session_id for request in env.harness.requests}
    crash_ids: dict[str, set[str]] = {}
    for request in env.harness.requests:
        crash_ids.setdefault(request.role, set()).add(request.session_id)
    assert crash_ids == baseline_ids
    role_for_node = {
        "plan": "lead",
        "product": "product",
        "architect": "architect",
        "design": "design",
        "build": "build",
        "qa": "qa",
        "security": "security",
        "release": "release",
        "review": "review",
    }
    if target in role_for_node:
        role = role_for_node[target]
        reqs = requests_for(env, role)
        assert len(reqs) >= 2, (target, len(reqs))
        assert len({r.session_id for r in reqs}) == 1, target


@pytest.mark.parametrize(
    "target",
    [
        "prepare",
        "plan",
        "product",
        "architect",
        "design",
        "build",
        "checks",
        "qa",
        "security",
        "release",
        "review",
        "commit",
        "sync",
        "integrate",
        "finish",
    ],
)
def test_crash_at_every_non_interrupt_node_recovers_with_same_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    baseline_outcome, baseline_ids = _baseline(tmp_path)
    env, tracker = _all_role_env(tmp_path, "crash-ws")
    session = _session(tmp_path, env, f"crash-{target}")
    original = graph_mod._after_side_effects
    tripped = {"done": False}

    def crash_hook(node: str) -> None:
        if node == target and not tripped["done"]:
            tripped["done"] = True
            raise Crash()
        original(node)

    monkeypatch.setattr(graph_mod, "_after_side_effects", crash_hook)
    with pytest.raises(Crash):
        session.start()
    monkeypatch.setattr(graph_mod, "_after_side_effects", original)
    session.reopen()
    session.invoke_none()
    _assert_crash_result(session, tracker, env, baseline_outcome, baseline_ids, target)
    session.close()


def test_crash_at_ask_node_recovers_after_reopening(tmp_path: Path) -> None:
    repo = tmp_path / "repo"

    def setup(name: str) -> tuple[Env, TrackingWorkspace, Session]:
        env, tracker = _all_role_env(tmp_path, name)
        question_cb = lambda r: rr(r, plan_output([], question="Which db?"), text="question")
        final_cb = lambda r: rr(r, plan_output([], summary="Final plan"), text="final plan")
        env.harness.script[("lead", 0)] = question_cb
        env.harness.script[("lead", 1)] = final_cb
        session = Session(
            tmp_path,
            env,
            repo=repo,
            checks=["pytest"],
            db_name=f"{name}.db",
        )
        return env, tracker, session

    env_base, _tracker_base, base = setup("base-ask")
    base.start()
    base_question = base.pending()
    assert base_question is not None
    base.invoke(Command(resume={base_question["interrupt_id"]: "Use sqlite"}))
    baseline_outcome = base.result()
    assert baseline_outcome is not None and baseline_outcome[0] == "integrated"
    baseline_ids: dict[str, set[str]] = {}
    for request in env_base.harness.requests:
        baseline_ids.setdefault(request.role, set()).add(request.session_id)
    base.close()

    env, tracker, session = setup("crash-ask")
    session.start()
    question = session.pending()
    assert question is not None
    original = graph_mod._after_side_effects
    tripped = {"done": False}

    def crash_hook(node: str) -> None:
        if node == "ask" and not tripped["done"]:
            tripped["done"] = True
            raise Crash()
        original(node)

    # pytest monkeypatch is not a fixture here; install and always restore.
    graph_mod._after_side_effects = crash_hook
    try:
        with pytest.raises(Crash):
            session.invoke(Command(resume={question["interrupt_id"]: "Use sqlite"}))
    finally:
        graph_mod._after_side_effects = original
    session.reopen()
    session.invoke_none()
    pending_after = session.pending()
    assert pending_after is not None
    assert pending_after["interrupt_id"] == question["interrupt_id"]
    assert pending_after["kind"] == "question"
    session.invoke(Command(resume={pending_after["interrupt_id"]: "Use sqlite"}))
    _assert_crash_result(session, tracker, env, baseline_outcome, baseline_ids, "ask")
    assert not requests_for(env, "lead")[0].session_id == requests_for(env, "lead")[1].session_id
    session.close()


def test_crash_after_clean_merge_reruns_checks_on_merged_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, tracker = _all_role_env(tmp_path, "merge-ws", merge_results=["merged"])
    session = _session(tmp_path, env, "merge-crash")
    original = graph_mod._after_side_effects
    tripped = {"done": False}

    def crash_hook(node: str) -> None:
        if node == "sync" and not tripped["done"]:
            tripped["done"] = True
            raise Crash()
        original(node)

    monkeypatch.setattr(graph_mod, "_after_side_effects", crash_hook)
    with pytest.raises(Crash):
        session.start()
    monkeypatch.setattr(graph_mod, "_after_side_effects", original)
    session.reopen()
    session.invoke_none()
    result = session.result()
    assert result is not None and result[0] == "integrated"
    assert session.pending() is None
    values = session.values()
    assert values["checked_tree"] != values["approved_tree"]
    assert len(env.checks.calls) == 2
    assert values["approved_tree"][:12] in str(env.checks.calls[0]["cwd"])
    assert values["checked_tree"][:12] in str(env.checks.calls[1]["cwd"])
    assert "merged.txt" in env.ws._tickets[Path(values["ws_path"])].changes
    assert len(requests_for(env, "review")) == 1
    assert len(requests_for(env, "qa")) == 1
    assert values["verdicts"]["review"]["tree"] == values["approved_tree"]
    assert tracker.integration_transitions == [result[1]]
    assert all(tree == values["approved_tree"] for tree in tracker.commit_trees)
    session.close()
