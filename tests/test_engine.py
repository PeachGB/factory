"""The engine on pipeline documents: groups, approval, escalation, changes, research and merge tickets."""
from __future__ import annotations

import dataclasses
import json
import random
import threading
import types
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
from langgraph.types import Command

import factory_graph.graph as graph_mod
from factory_graph import config, pipeline
from factory_graph.agents import builtin_agents
from factory_graph.api.schema import PipelineDoc
from factory_graph.contracts import CommandResult, Output, Status
from factory_graph.graph import ProvidersUnavailable, RoleSettings, build_graph
from test_graph import (
    Env, Session, build_callback, failed_callback, make_env, plan_output, report_output, requests_for, rr,
    verdict_output,
)
from test_pipeline import _errors, _random_merge, _random_work

AGENTS = builtin_agents(config.defaults())
BLOCKER = [{"severity": "blocker", "where": "a.py:1", "problem": "wrong", "fix": "right"}]


def compiled(name_or_doc: str | dict[str, Any]) -> pipeline.Compiled:
    if isinstance(name_or_doc, str):
        text = resources.files("factory_graph").joinpath("builtin", "pipelines", f"{name_or_doc}.json").read_text()
        name_or_doc = json.loads(text)
    return pipeline.compile(name_or_doc, AGENTS)


class Records:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()

    def run_started(self, *, key: str, **data: Any) -> int:
        with self.lock:
            self.runs[key] = {**data, "resumes": self.runs.get(key, {}).get("resumes", -1) + 1}
        return len(self.runs)

    def run_finished(self, key: str, **data: Any) -> None:
        with self.lock:
            self.runs[key].update(data)

    def event(self, kind: str, data: dict[str, Any], **_where: Any) -> None:
        self.events.append((kind, data))


class Changes:
    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.moved: list[int] = []

    def add(self, text: str) -> None:
        self.rows.append(types.SimpleNamespace(id=len(self.rows) + 1, text=text))

    def pending(self, _ticket_id: str) -> list[Any]:
        return [r for r in self.rows if r.id not in self.moved]

    def move(self, _ticket_id: str, change: Any) -> None:
        self.moved.append(change.id)


class Run(Session):
    """A Session on any pipeline, with the ports of the service."""

    def __init__(
        self, tmp_path: Path, doc: str | dict[str, Any] = "default", *, manual: bool = False,
        checks: tuple[str, ...] = ("pytest",), env: Env | None = None, state: dict[str, Any] | None = None,
        **deps: Any,
    ) -> None:
        self.pipeline = compiled(doc)
        self.manual = manual
        self.records = Records()
        self.changes_port = Changes()
        env = env or make_env(tmp_path)
        roles = {}
        for node in self.pipeline.nodes.values():
            if node.type == "agent":
                agent = AGENTS[node.agent]
                key = "lead" if agent.role == "lead" else node.id
                roles[key] = RoleSettings(config.Access(agent.access), config.ROLE_OUTPUT[agent.role])
        env.prompts.update({key: f"PROMPT {key}" for key in roles})
        env.deps = dataclasses.replace(
            env.deps, roles=roles, recorder=self.records, changes=self.changes_port,
            approval_required=lambda: self.manual, **deps,
        )
        super().__init__(tmp_path, env, checks=checks)
        self.initial.update(state or {})

    def _open(self) -> None:
        super()._open()
        self.graph = build_graph(self.env.deps, self.graph.checkpointer, self.pipeline)

    def answer(self, **answer: Any) -> Any:
        question = self.pending()
        assert question is not None
        return self.invoke(Command(resume={question["interrupt_id"]: answer}))

    def builds(self) -> list[Any]:
        return requests_for(self.env, "build")


def builds(run: Run, times: int = 6, key: str = "build") -> None:
    for i in range(times):
        run.env.harness.script[(key, i)] = build_callback(run.env.ws)


def reject(request: Any) -> Any:
    return rr(request, verdict_output("reject", findings=BLOCKER))


# --- groups -----------------------------------------------------------------

def test_group_members_run_at_the_same_time_on_the_checked_tree(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    together = threading.Barrier(3, timeout=10)

    def meet(request: Any) -> Any:
        together.wait()
        return rr(request, verdict_output())

    for role in ("qa", "security", "review"):
        run.env.harness.script[(role, 0)] = meet
    run.start()
    assert run.result() is not None and run.result()[0] == "integrated"
    tree = run.values()["approved_tree"]
    assert {v["tree"] for v in run.values()["verdicts"].values()} == {tree}
    nodes = [data["node"] for kind, data in run.records.events if kind == "stage"]
    assert nodes == ["prepare", "plan", "build", "checks", "verify", "integrate", "integrate", "integrate"]
    records = {r["node"]: r for r in run.records.runs.values()}
    assert records["plan"]["role"] == "lead" and records["review"]["agent"] == "review"
    assert records["checks"]["output"]["passed"] is True
    run.close()


def test_group_joins_the_findings_of_every_reject(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    run.env.harness.script[("qa", 0)] = reject
    run.env.harness.script[("review", 0)] = reject
    # A reject counts even when another member had no provider.
    run.env.harness.script[("security", 0)] = failed_callback(Status.LIMIT, "no quota")
    run.start()
    assert run.result()[0] == "integrated"
    assert run.values()["rejections"] == 1
    task = run.builds()[1].task
    assert "qa rejected the work" in task and "review rejected the work" in task
    assert len([f for f in run.values()["feedback"] if "rejected" in f]) == 1
    assert len(requests_for(run.env, "security")) == 2
    run.close()


def test_group_without_a_provider_runs_again_in_the_same_sessions(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    run.env.harness.script[("qa", 0)] = failed_callback(Status.LIMIT, "no quota")
    with pytest.raises(ProvidersUnavailable, match="no quota"):
        run.start()
    first = {r.role: r.session_id for r in run.env.harness.requests}
    run.reopen()
    run.invoke_none()
    assert run.result()[0] == "integrated"
    for role in ("qa", "security", "review"):
        sessions = [r.session_id for r in requests_for(run.env, role)]
        assert sessions == [first[role]] * 2
        assert run.records.runs[first[role]]["resumes"] == 1
    run.close()


def test_group_asks_about_the_failed_member_and_runs_only_that_one(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    run.env.harness.script[("security", 0)] = failed_callback(Status.FAILED, "broken pipe")
    run.start()
    question = run.pending()
    assert question["kind"] == "retry" and question["context"]["roles"] == ["security"]
    assert "broken pipe" in question["question"]
    run.resume("look at the auth code")
    assert run.result()[0] == "integrated"
    assert len(requests_for(run.env, "qa")) == len(requests_for(run.env, "review")) == 1
    again = requests_for(run.env, "security")[1]
    assert "look at the auth code" in again.task
    assert again.session_id != requests_for(run.env, "security")[0].session_id
    run.close()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(Status.TIMEOUT, "TIMEOUT"), (Status.TURNS, "TURNS")],
)
def test_group_retry_ask_status_comes_from_the_failed_member(
    tmp_path: Path, status: Status, expected: str,
) -> None:
    run = Run(tmp_path, max_turn_continuations=0)
    builds(run)
    run.env.harness.script[("security", 0)] = failed_callback(status, "member trouble")
    run.start()
    question = run.pending()
    assert question is not None
    assert question["kind"] == "retry" and question["context"]["roles"] == ["security"]
    assert question["context"]["status"] == expected
    run.close()


def test_group_retries_an_invalid_verdict_once_and_then_asks(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    invalid = lambda request: rr(request, verdict_output("accept", findings=BLOCKER))
    run.env.harness.script[("qa", 0)] = invalid
    run.env.harness.script[("qa", 1)] = invalid
    run.start()
    assert run.pending()["kind"] == "invalid_verdict"
    assert len(requests_for(run.env, "qa")) == 2 and len(requests_for(run.env, "review")) == 1
    run.resume("retry")
    assert run.result()[0] == "integrated"
    run.close()


def test_group_that_changed_the_tree_stops(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)

    def touch(request: Any) -> Any:
        run.env.ws.touch(request.cwd, "evil.py")
        return rr(request, verdict_output())

    run.env.harness.script[("qa", 0)] = touch
    run.start()
    question = run.pending()
    assert question["kind"] == "tree_changed" and question["context"]["roles"] == ["qa", "security", "review"]
    assert run.values()["verdicts"] == {} and run.values()["approved_tree"] is None
    run.resume("retry")
    assert run.result()[0] == "integrated"
    assert len(requests_for(run.env, "review")) == 2
    run.close()


def test_crash_after_a_group_uses_the_same_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(tmp_path)
    builds(run)

    def crash(node: str) -> None:
        if node == "verify":
            raise KeyboardInterrupt

    monkeypatch.setattr(graph_mod, "_after_side_effects", crash)
    with pytest.raises(KeyboardInterrupt):
        run.start()
    monkeypatch.undo()
    run.reopen()
    run.invoke_none()
    assert run.result()[0] == "integrated"
    assert len({r.session_id for r in requests_for(run.env, "review")}) == 1
    run.close()


# --- escalation -------------------------------------------------------------

def test_third_build_after_two_rejects_goes_to_the_stronger_chain(tmp_path: Path) -> None:
    strong: list[Any] = []

    class Strong:
        def run(self, request: Any) -> Any:
            strong.append(request)
            return build_callback(run.env.ws)(request)

    run = Run(tmp_path, escalated_harness_for=lambda key: Strong() if key == "build" else None)
    builds(run)
    run.env.checks.results.append(CommandResult(exit_code=1, output="red"))   # does not count
    run.env.harness.script[("review", 0)] = reject
    run.env.harness.script[("review", 1)] = reject
    run.env.limits.build_rounds = 5
    run.start()
    assert run.result()[0] == "integrated"
    assert len(run.builds()) == 3 and len(strong) == 1
    run.close()


# --- approval ---------------------------------------------------------------

def test_manual_mode_commits_only_the_approved_tree(tmp_path: Path) -> None:
    run = Run(tmp_path, manual=True)
    builds(run)
    run.start()
    question = run.pending()
    assert question["kind"] == "approval" and question["context"]["node"] == "approval"
    tree = question["context"]["tree"]
    assert question["context"]["files"] == ["main.py"] and tree == run.values()["approved_tree"]
    assert run.values()["commit_sha"] is None
    run.reopen()
    run.answer(decision="approve", text="")
    assert run.result()[0] == "integrated"
    run.close()


def test_a_worktree_edited_before_the_answer_goes_back_to_checks(tmp_path: Path) -> None:
    run = Run(tmp_path, manual=True)
    builds(run)
    run.start()
    first = run.pending()["context"]["tree"]
    run.env.ws.touch(run.values()["ws_path"], "by-hand.py")
    run.answer(decision="approve", text="")
    question = run.pending()
    assert question["kind"] == "approval" and question["context"]["tree"] != first
    assert len(run.env.checks.calls) == 2 and len(requests_for(run.env, "review")) == 2
    run.answer(decision="approve", text="")
    assert run.result()[0] == "integrated"
    run.close()


def test_a_user_reject_reaches_build_even_at_the_round_limit(tmp_path: Path) -> None:
    run = Run(tmp_path, manual=True)
    builds(run)
    run.env.limits.build_rounds = 1
    run.start()
    run.answer(decision="reject", text="abandon the blue button")
    assert run.pending()["kind"] == "approval"
    assert "The user rejected the result: abandon the blue button" in run.builds()[1].task
    assert run.values()["rejections"] == 1
    run.resume("approve")                       # what the command line sends
    assert run.result()[0] == "integrated"
    run.close()


def test_switching_to_manual_holds_a_ticket_that_was_past_the_gate(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    commit = run.env.ws.commit

    def killed(*_args: Any) -> str:
        raise KeyboardInterrupt

    run.env.ws.commit = killed  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        run.start()
    run.env.ws.commit = commit  # type: ignore[method-assign]
    run.manual = True                  # the route to commit is already in the checkpoint
    run.reopen()
    run.invoke_none()
    assert run.pending()["kind"] == "approval" and run.values()["commit_sha"] is None
    run.answer(decision="approve", text="")
    assert run.result()[0] == "integrated"
    run.close()


def test_drawn_approval_asks_also_in_automatic_mode_and_only_once_in_manual(tmp_path: Path) -> None:
    doc = json.loads(resources.files("factory_graph").joinpath("builtin", "pipelines", "default.json").read_text())
    doc["nodes"].append({"id": "ok", "type": "approval"})
    for edge in doc["edges"]:
        if edge["from"] == "verify" and edge["on"] == "accept":
            edge["to"] = "ok"
    doc["edges"] += [{"from": "ok", "on": "approved", "to": "integrate"},
                     {"from": "ok", "on": "rejected", "to": "build"}]
    for manual in (False, True):
        (tmp_path / str(manual)).mkdir()
        run = Run(tmp_path / str(manual), doc, manual=manual)
        builds(run)
        run.start()
        assert run.pending()["context"]["node"] == "ok"
        run.answer(decision="approve", text="")
        assert run.result()[0] == "integrated"
        run.close()


# --- the guard --------------------------------------------------------------

def guarded_state(run: Run) -> dict[str, Any]:
    run.start()
    state = dict(run.values())
    graph_mod._guard_commit(graph_mod.Flow(run.pipeline), state)
    return state


def test_guard_reads_facts_not_the_document(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    state = guarded_state(run)
    flow = graph_mod.Flow(run.pipeline)
    tree = state["approved_tree"]
    for broken in (
        {"approved_tree": None},
        {"checked_tree": "other"},
        {"checks_result": {"passed": False}},
        {"verdicts": {k: v for k, v in state["verdicts"].items() if k != "qa"}},
        {"verdicts": {**state["verdicts"], "extra": {"tree": tree, "verdict": verdict_output("reject")}}},
        {"builders": ["build", "review"]},
    ):
        with pytest.raises(RuntimeError):
            graph_mod._guard_commit(flow, {**state, **broken})
    run.close()


def test_guard_requires_a_planned_optional_group_member(tmp_path: Path) -> None:
    doc = json.loads(resources.files("factory_graph").joinpath("builtin", "pipelines", "default.json").read_text())
    for node in doc["nodes"]:
        if node["id"] == "qa":
            node["optional"] = True
    run = Run(tmp_path, doc)
    builds(run)
    run.env.harness.script[("lead", 0)] = lambda request: rr(request, plan_output(["qa"]))
    run.start()
    flow = graph_mod.Flow(run.pipeline)
    state = dict(run.values())
    assert "qa" in state["verdicts"]
    assert "qa" in flow.must_accept
    state["verdicts"] = {k: v for k, v in state["verdicts"].items() if k != "qa"}
    with pytest.raises(RuntimeError, match="qa"):
        graph_mod._guard_commit(flow, state)
    run.close()


def test_guard_requires_a_drawn_approval_even_in_automatic_mode(tmp_path: Path) -> None:
    doc = json.loads(resources.files("factory_graph").joinpath("builtin", "pipelines", "default.json").read_text())
    doc["nodes"].append({"id": "ok", "type": "approval"})
    for edge in doc["edges"]:
        if edge["from"] == "verify" and edge["on"] == "accept":
            edge["to"] = "ok"
    doc["edges"] += [
        {"from": "ok", "on": "approved", "to": "integrate"},
        {"from": "ok", "on": "rejected", "to": "build"},
    ]
    run = Run(tmp_path, doc)
    builds(run)
    run.start()
    flow = graph_mod.Flow(run.pipeline)
    state = dict(run.values())
    assert flow.must_approve is True
    assert state["approval"] is None
    with pytest.raises(RuntimeError, match="approval"):
        graph_mod._guard_commit(flow, state)
    with pytest.raises(RuntimeError, match="approval"):
        graph_mod._commit_node(run.env.deps, state, flow)
    assert run.env.ws._integration_tip is None
    run.answer(decision="approve", text="")
    assert run.result()[0] == "integrated"
    run.close()


# --- changes ----------------------------------------------------------------

def test_a_change_before_the_first_build_plans_again_with_new_sessions(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)

    def interrupted(request: Any) -> Any:
        run.changes_port.add("Use CSV, not XLSX")
        raise KeyboardInterrupt

    run.env.harness.script[("build", 0)] = interrupted
    with pytest.raises(KeyboardInterrupt):
        run.start()
    run.reopen()
    run.invoke_none()
    assert run.result()[0] == "integrated"
    assert len(requests_for(run.env, "lead")) == 2
    first, second = run.builds()
    assert first.session_id != second.session_id
    for request in [requests_for(run.env, "lead")[1], second, requests_for(run.env, "review")[0]]:
        assert "Changes requested by the user:\n- Use CSV, not XLSX" in request.task
    assert run.values()["changes"] == [{"id": 1, "text": "Use CSV, not XLSX", "effect": "added"}]
    assert run.values()["round"] == 1
    run.close()


def test_a_change_after_review_reopens_the_work(tmp_path: Path) -> None:
    run = Run(tmp_path, manual=True)
    builds(run)
    run.env.limits.build_rounds = 1
    run.start()
    run.changes_port.add("Also the footer")
    run.answer(decision="approve", text="")         # answered before the change was read
    assert run.pending()["kind"] == "approval"
    assert run.values()["changes"][0]["effect"] == "reopened"
    assert "Also the footer" in run.builds()[1].task
    assert len(requests_for(run.env, "review")) == 2
    assert run.values()["approval"] is None
    run.answer(decision="approve", text="")
    assert run.result()[0] == "integrated"
    run.close()


def test_a_change_while_landing_becomes_its_own_ticket(tmp_path: Path) -> None:
    run = Run(tmp_path)
    builds(run)
    commit = run.env.ws.commit

    def late(*args: Any) -> str:
        run.changes_port.add("One more thing")
        return commit(*args)

    run.env.ws.commit = late  # type: ignore[method-assign]
    run.start()
    assert run.result()[0] == "integrated"
    assert run.changes_port.moved == [1] and run.values()["changes"] == []
    run.close()


def test_a_crash_before_the_change_is_saved_applies_it_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(tmp_path)
    builds(run)
    run.changes_port.add("Early wish")

    def crash(node: str) -> None:
        if node == "prepare":
            raise KeyboardInterrupt

    monkeypatch.setattr(graph_mod, "_after_side_effects", crash)
    with pytest.raises(KeyboardInterrupt):
        run.start()
    monkeypatch.undo()
    run.reopen()
    run.invoke_none()
    assert [c["text"] for c in run.values()["changes"]] == ["Early wish"]
    assert run.builds()[0].task.count("Early wish") == 1
    run.close()


def test_a_second_change_during_the_entry_node_gets_a_new_session(tmp_path: Path) -> None:
    run = Run(tmp_path, "research", checks=(), state={"kind": "research"})

    def first(request: Any) -> Any:
        run.changes_port.add("A")
        raise KeyboardInterrupt

    def stop(request: Any) -> Any:
        run.changes_port.add("B")
        raise KeyboardInterrupt

    run.env.harness.script[("investigate", 0)] = first
    run.env.harness.script[("investigate", 1)] = stop
    for step in (run.start, run.invoke_none):
        with pytest.raises(KeyboardInterrupt):
            step()
        run.reopen()
    run.invoke_none()
    investigate = requests_for(run.env, "investigate")
    assert len(investigate) == 3
    assert investigate[1].session_id != investigate[2].session_id
    assert "- B" in investigate[2].task
    run.close()


# --- other nodes and kinds ----------------------------------------------------

def drawn_doc() -> dict[str, Any]:
    """plan -> architect -> question -> build -> checks -> (docs only? review : qa -> review) -> integrate"""
    return {
        "schema": 1, "id": "drawn", "name": "Drawn", "kind": "work", "fixer": "build",
        "limits": {"build_rounds": 3, "conflict_rounds": 2}, "layout": {},
        "nodes": [
            {"id": "plan", "type": "agent", "agent": "lead", "optional": False},
            {"id": "architect", "type": "agent", "agent": "architect", "optional": False},
            {"id": "ask-color", "type": "question", "text": "Which color?"},
            {"id": "build", "type": "agent", "agent": "build", "optional": False},
            {"id": "checks", "type": "checks"},
            {"id": "docs-only", "type": "condition",
             "test": {"field": "changed_files", "op": "any_glob", "value": ["docs/*"]}},
            {"id": "qa", "type": "agent", "agent": "qa", "optional": False},
            {"id": "review", "type": "agent", "agent": "review", "optional": False},
            {"id": "integrate", "type": "integrate"},
        ],
        "edges": [
            {"from": "plan", "on": "ok", "to": "architect"}, {"from": "architect", "on": "ok", "to": "ask-color"},
            {"from": "ask-color", "on": "answered", "to": "build"},
            {"from": "build", "on": "ok", "to": "checks"},
            {"from": "checks", "on": "pass", "to": "docs-only"}, {"from": "checks", "on": "fail", "to": "build"},
            {"from": "docs-only", "on": "yes", "to": "review"}, {"from": "docs-only", "on": "no", "to": "qa"},
            {"from": "qa", "on": "accept", "to": "review"}, {"from": "qa", "on": "reject", "to": "build"},
            {"from": "review", "on": "accept", "to": "integrate"}, {"from": "review", "on": "reject", "to": "architect"},
            {"from": "integrate", "on": "conflict", "to": "build"},
        ],
    }


def second_writer_doc() -> dict[str, Any]:
    """plan -> build -> checks; fail -> fix -> docs (report) -> checks; pass -> review."""
    edges = [
        ("plan", "ok", "build"),
        ("build", "ok", "checks"),
        ("checks", "pass", "review"),
        ("checks", "fail", "fix"),
        ("fix", "ok", "docs"),
        ("docs", "ok", "checks"),
        ("review", "accept", "integrate"),
        ("review", "reject", "fix"),
        ("integrate", "conflict", "fix"),
    ]
    return {
        "schema": 1, "id": "second-writer", "name": "Second writer", "kind": "work",
        "fixer": "fix",
        "limits": {"build_rounds": 3, "conflict_rounds": 2}, "layout": {},
        "nodes": [
            {"id": "plan", "type": "agent", "agent": "lead", "optional": False},
            {"id": "build", "type": "agent", "agent": "build", "optional": False},
            {"id": "checks", "type": "checks"},
            {"id": "fix", "type": "agent", "agent": "build", "optional": False},
            {"id": "docs", "type": "agent", "agent": "architect", "optional": False},
            {"id": "review", "type": "agent", "agent": "review", "optional": False},
            {"id": "integrate", "type": "integrate"},
        ],
        "edges": [
            {"from": source, "on": outcome, "to": target}
            for source, outcome, target in edges
        ],
    }


def test_report_after_a_second_writer_runs_without_a_false_question(tmp_path: Path) -> None:
    run = Run(tmp_path, second_writer_doc())
    builds(run)
    builds(run, key="fix")
    run.env.harness.script[("review", 0)] = reject
    run.start()
    assert run.pending() is None
    assert run.result()[0] == "integrated"
    assert len(requests_for(run.env, "docs")) == 1
    run.close()


@pytest.mark.parametrize(("path", "qa_runs"), [("docs/a.md", 0), ("src/a.py", 1)])
def test_question_condition_and_reject_edge(tmp_path: Path, path: str, qa_runs: int) -> None:
    run = Run(tmp_path, drawn_doc())
    for i in range(3):
        run.env.harness.script[("build", i)] = build_callback(run.env.ws, path)
    run.env.harness.script[("review", 0)] = reject
    run.start()
    question = run.pending()
    assert question["kind"] == "question" and question["question"] == "Which color?"
    run.resume("Green")
    assert run.result()[0] == "integrated"
    assert "Which color?\n  Answer: Green" in run.builds()[0].task
    # The drawing sends a rejected review to the architect, who sees why. The question is not asked twice.
    designs = requests_for(run.env, "architect")
    assert len(designs) == 2 and "review rejected" in designs[1].task
    assert len(requests_for(run.env, "qa")) == qa_runs * 2
    run.close()


def test_research_ends_in_a_report_and_lands_nothing(tmp_path: Path) -> None:
    run = Run(tmp_path, "research", checks=(), state={"kind": "research", "template": "research"})
    run.start()
    result = run.values()["result"]
    assert run.result()[0] == "reported" and result["status"] == "reported"
    assert list(result["reports"]) == ["investigate"]
    assert run.env.ws._integration_tip is None
    run.close()


def merge_state() -> dict[str, Any]:
    return {"kind": "merge", "plan": plan_output([])}


def test_clean_merge_ticket_is_checked_and_reviewed(tmp_path: Path) -> None:
    run = Run(tmp_path, "devops", state=merge_state())
    run.start()
    assert run.result()[0] == "integrated"
    assert not requests_for(run.env, "resolver")
    assert len(requests_for(run.env, "tester")) == len(requests_for(run.env, "reviewer")) == 1
    assert len(run.env.checks.calls) == 1
    run.close()


def test_conflicted_merge_goes_through_the_resolver(tmp_path: Path) -> None:
    run = Run(tmp_path, "devops", state=merge_state())
    run.env.ws.script_merge("conflict")
    builds(run, key="resolver")
    run.env.harness.script[("reviewer", 0)] = reject
    run.start()
    assert run.result()[0] == "integrated"
    assert "Merge conflict in" in requests_for(run.env, "resolver")[0].task
    assert len(requests_for(run.env, "resolver")) == 2
    run.close()


# --- any valid drawing --------------------------------------------------------

def test_random_pipelines_with_random_agents_never_land_unreviewed_work(tmp_path: Path) -> None:
    rng = random.Random(7)
    landed = asked = 0
    for index in range(60):
        raw = _random_merge(rng, f"p{index}") if index % 5 == 0 else _random_work(rng, f"p{index}")
        if _errors(pipeline.validate(PipelineDoc.model_validate(raw), AGENTS)):
            continue
        base = tmp_path / str(index)
        base.mkdir()
        manual = rng.random() < 0.3
        run = Run(base, raw, manual=manual, state=merge_state() if raw["kind"] == "merge" else {
            "template": rng.choice(["bug", "feature"]), "priority": rng.choice(["high", "low"])})
        env, flow = run.env, graph_mod.Flow(run.pipeline)
        passed: set[str] = set()
        accepts: dict[str, set[str]] = {}
        rejects: set[str] = set()
        approved: set[str] = set()

        def role_run(request: Any) -> Any:
            env.harness.requests.append(request)
            if request.output is Output.PLAN:
                roles = [r for r in ("product", "architect", "design", "qa", "security", "release") if rng.random() < 0.5]
                return rr(request, plan_output(roles))
            luck = rng.random()
            if luck < 0.05:
                return rr(request, None, status=Status.FAILED, error="boom")
            if request.output is Output.REPORT:
                if request.access is config.Access.WRITE:
                    env.ws.touch(request.cwd, rng.choice(["src/a.py", "docs/b.md"]))
                return rr(request, report_output())
            tree = env.ws.snapshot(info())
            if luck < 0.3:
                rejects.add(tree)
                return rr(request, verdict_output("reject", findings=BLOCKER))
            accepts.setdefault(tree, set()).add(request.role)
            return rr(request, verdict_output())

        def info() -> Any:
            return next(iter(env.ws._tickets.values())).info

        def check(*_args: Any) -> CommandResult:
            ok = rng.random() < 0.75
            if ok:
                passed.add(env.ws.snapshot(info()))
            return CommandResult(exit_code=0 if ok else 1, output="")

        commit = env.ws.commit

        def guarded(ws: Any, message: str, tree: str) -> str:
            plan = set((run.values().get("plan") or {}).get("roles") or [])
            needed = {
                k for k in flow.must_accept if not flow.nodes[k].optional or flow.roles[k] in plan
            }
            assert tree in passed and tree not in rejects
            assert needed <= accepts.get(tree, set())
            assert any(flow.roles[k] == "review" for k in accepts[tree])
            assert not manual or tree in approved
            return commit(ws, message, tree)

        env.harness.run = role_run  # type: ignore[method-assign]
        env.checks.run = check  # type: ignore[method-assign]
        env.ws.commit = guarded  # type: ignore[method-assign]
        run.start()
        for _ in range(60):
            question = run.pending()
            if question is None:
                break
            asked += 1
            if question["kind"] == "approval":
                approved.add(question["context"]["tree"])
                run.answer(decision="approve", text="")
            else:
                run.resume("go on")
        else:
            run.resume("abandon")
        assert run.result() is not None
        landed += run.result()[0] == "integrated"
        run.close()
    assert landed > 20 and asked > 10
