from __future__ import annotations

import dataclasses
import json
import multiprocessing as mp
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from factory_graph import graph, runlog
from factory_graph.app import App, AppError
from factory_graph.config import load
from factory_graph.contracts import (
    Access,
    Capabilities,
    HarnessDeps,
    ModelRef,
    Output,
    Plan,
    Report,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
    WorkspaceError,
)
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.gitflow import GitWorkspace
from factory_graph.graph import initial_state, thread_config
from factory_graph.harness.fake import FakeHarness
from factory_graph.harness.fallback import FallbackHarness
from factory_graph.queue import CRASH_STOP, TicketQueue
from factory_graph.worker import Worker


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


def _config(tmp_path: Path, extra: str = "") -> Any:
    path = tmp_path / "config.toml"
    path.write_text('[sandbox]\nmode = "off"\n' + extra, encoding="utf-8")
    return load(path, _env(tmp_path))


def _report_result(
    request: RoleRequest,
    *,
    summary: str = "done",
    files_changed: list[str] | None = None,
    follow_ups: list[dict[str, str]] | None = None,
    status: Status = Status.OK,
    text: str = "done",
) -> RoleResult:
    if status is not Status.OK:
        return RoleResult(
            status=status,
            text=text,
            output=None,
            session_id=request.session_id,
            model=request.model.model,
            error=text,
        )
    payload = {
        "summary": summary,
        "files_changed": files_changed or [],
        "checks_run": [],
        "risks": [],
        "follow_ups": follow_ups or [],
    }
    output = Report.model_validate(payload).model_dump(mode="json")
    return RoleResult(
        status=Status.OK,
        text=summary,
        output=output,
        session_id=request.session_id,
        usage=Usage(),
        model=request.model.model,
    )


def _plan_result(
    request: RoleRequest,
    *,
    question: str | None = None,
    summary: str = "plan",
) -> RoleResult:
    payload = {
        "summary": summary,
        "acceptance_criteria": ["acceptance"],
        "roles": [],
        "build_task": "build it",
        "commit_message": "commit it",
        "question": question,
        "follow_ups": [],
    }
    output = Plan.model_validate(payload).model_dump(mode="json")
    return RoleResult(
        status=Status.OK,
        text=summary,
        output=output,
        session_id=request.session_id,
        usage=Usage(),
        model=request.model.model,
    )


def _limit_result(request: RoleRequest) -> RoleResult:
    return RoleResult(
        status=Status.LIMIT,
        text="",
        output=None,
        session_id=request.session_id,
        model=request.model.model,
        error="provider at limit",
    )


def _touch_build(workspace: FakeWorkspace, follow_ups: list[dict[str, str]] | None = None):
    def build(request: RoleRequest) -> RoleResult:
        workspace.touch()
        return _report_result(
            request, files_changed=["changed.txt"], follow_ups=follow_ups,
        )
    return build


def _queue(config: Any, state: Path) -> TicketQueue:
    return TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
    )


def _worker(
    config: Any,
    state: Path,
    script: dict[tuple[str, int], Any],
    workspace: FakeWorkspace,
) -> tuple[Worker, TicketQueue, FakeHarness]:
    queue = _queue(config, state)
    fake = FakeHarness(script=script)
    worker = Worker(config, state, harness=fake, workspace=workspace, queue=queue)
    return worker, queue, fake


def test_integrated_outcome_records_done(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, queue, fake = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("integrated", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.error is None
    assert after.result is not None
    assert after.result["status"] == "integrated"
    assert after.result["sha"]
    assert (state / "checkpoints.db").exists()
    assert stat.S_IMODE((state / "checkpoints.db").stat().st_mode) == 0o600
    assert [request.role for request in fake.requests] == ["lead", "build", "review"]


def test_no_false_done_when_is_integrated_is_false(tmp_path: Path) -> None:
    class LyingWorkspace(FakeWorkspace):
        def integrate(self, ws):
            from factory_graph.contracts import IntegrationResult
            return IntegrationResult(status="integrated", sha="deadbeef" * 5, detail="")

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = LyingWorkspace()
    worker, queue, _fake = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("lying", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.state != "done"
    assert after.error is not None


def test_sigterm_inside_the_recorder_transaction_leaves_the_ticket_claimable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("factory_graph.queue._LOCK_TIMEOUT_MS", 1000)
    monkeypatch.setattr("factory_graph.db._LOCK_TIMEOUT_MS", 1000)
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, queue, _fake = _worker(
        config,
        state,
        {("lead", 0): _plan_result, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("sigterm", repo=str(tmp_path / "repo"))
    real = runlog.Recorder._insert_run_event
    hits: list[str] = []

    def hit(self: Any, kind: str, *args: Any) -> None:
        real(self, kind, *args)
        if not hits and kind == "run_started":
            hits.append(kind)
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(runlog.Recorder, "_insert_run_event", hit)
    assert worker.run("once") == 1
    assert hits == ["run_started"]
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    assert after.error is None
    with queue.claim(ticket.id) as claim:
        assert claim.ticket.id == ticket.id
        claim.cancelled()


def test_change_saved_between_spin_off_and_done_becomes_a_ticket(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, queue, _fake = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("late wish", repo=str(tmp_path / "repo"))
    original = worker.app.redact_obj
    saved: list[str] = []

    def redact_and_save(value: Any) -> Any:
        if not saved:
            saved.append("late wish")
            queue.add_change(ticket.id, "late wish")
        return original(value)

    worker.app.redact_obj = redact_and_save  # type: ignore[method-assign]
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert queue.pending_changes(ticket.id) == []
    changes = queue.changes(ticket.id)
    assert len(changes) == 1
    assert changes[0].state == "moved" and changes[0].effect == "new_ticket"
    child = queue.get(changes[0].new_ticket_id)
    assert child is not None and child.state == "queued"
    assert child.title == "late wish"


def test_drain_claims_queued_tickets_after_a_crash_limit_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "\n[limits]\ncrash_claims = 1\n")
    state = tmp_path / "state"
    queue = _queue(config, state)
    crashed = queue.add("crashed", repo=str(tmp_path / "repo"), priority="high")
    innocent = queue.add("innocent", repo=str(tmp_path / "repo"), priority="low")
    _mark_ticket_running(state, crashed.id)
    workspace = _CrashSecureWorkspace()
    worker = Worker(
        config, state, harness=FakeHarness(script={("build", 0): _touch_build(workspace)}),
        workspace=workspace, queue=queue,
    )

    def fail_clear(ticket_id: str) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(queue, "clear_crashed", fail_clear)
    assert worker.run("drain") == 0
    after_crashed = queue.get(crashed.id)
    after_innocent = queue.get(innocent.id)
    assert after_crashed is not None and after_crashed.state == "failed"
    assert after_innocent is not None and after_innocent.state == "done"
    assert workspace.calls and set(workspace.calls) == {crashed.id}


def test_change_saved_between_spin_off_and_done_becomes_a_ticket_for_research(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add(
        "late research wish", repo=str(tmp_path), kind="research", template="research",
    )
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    original = worker.app.redact_obj
    saved: list[str] = []

    def redact_and_save(value: Any) -> Any:
        if not saved:
            saved.append("late research wish")
            queue.add_change(ticket.id, "late research wish")
        return original(value)

    worker.app.redact_obj = redact_and_save  # type: ignore[method-assign]
    values = {
        "reported_tree": "abc",
        "result": {
            "status": "reported",
            "reports": {
                "investigate": {
                    "summary": "done", "files_changed": [], "checks_run": [],
                    "risks": [], "follow_ups": [],
                },
            },
        },
    }
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, values)
    after = queue.get(ticket.id)
    assert after is not None and after.state == "done"
    assert queue.pending_changes(ticket.id) == []
    changes = queue.changes(ticket.id)
    assert len(changes) == 1
    assert changes[0].state == "moved" and changes[0].effect == "new_ticket"
    child = queue.get(changes[0].new_ticket_id)
    assert child is not None and child.state == "queued"
    assert child.title == "late research wish"


def test_worker_refuses_research_done_without_a_report(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    worker._active_ws = None
    ticket = queue.add("no report", repo=str(tmp_path), kind="research", template="research")
    with queue.claim(ticket.id) as claim:
        worker._record_finished(
            claim, None, {"reported_tree": "abc", "result": {"status": "reported"}},
        )
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error is not None
    assert "research without a report" in after.error


def test_worker_refuses_research_whose_worktree_changed_after_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_engine import compiled

    class ReportHarness:
        def capabilities(self) -> Capabilities:
            return Capabilities(
                enforces_access=True, sandboxed=True, resume=True, usage=True,
                max_access=Access.WRITE,
            )

        def run(self, request: RoleRequest) -> RoleResult:
            return _report_result(request)

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    ticket = queue.add(
        "changed research", repo=str(tmp_path), kind="research", template="research",
    )
    harness = ReportHarness()
    worker = Worker(config, state, harness=harness, workspace=workspace, queue=queue)
    worker.pipeline = compiled("research")
    worker.app.role_harnesses["investigate"] = harness
    worker.app.primary_models["investigate"] = worker.app.primary_models["architect"]
    worker.app._prompts["investigate"] = "p"
    config.roles["investigate"] = config.roles["architect"]

    def touch_after_finish(node: str) -> None:
        if node == "finish":
            workspace.touch()

    monkeypatch.setattr(graph, "_after_side_effects", touch_after_finish)
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error is not None
    assert "research without a report or with a changed worktree" in after.error


def test_failed_research_keeps_its_report_and_warns_if_securing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "research-report-secret-12345"
    monkeypatch.setenv("OPENCODE_API_KEY", secret)
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add(
        "failed research keeps report", repo=str(tmp_path),
        kind="research", template="research",
    )
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    workspace.touch(ws)
    report = {
        "summary": f"the answer {secret}", "files_changed": [], "checks_run": [],
        "risks": [], "follow_ups": [],
    }
    values = {
        "reported_tree": "abc",
        "result": {"status": "reported", "reports": {"investigate": report}},
    }
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, values)
    after = queue.get(ticket.id)
    assert after is not None and after.state == "failed"
    assert after.result is not None
    assert after.result["reports"]["investigate"]["summary"] == (
        "the answer [REDACTED:OPENCODE_API_KEY]"
    )
    assert secret not in json.dumps(after.result)
    assert "research without a report or with a changed worktree" in (after.error or "")

    warning_ws = _SecureFakeWorkspace(fail=True)
    warning_queue = _queue(config, tmp_path / "warning-state")
    warning_worker = Worker(
        config, tmp_path / "warning-state", harness=FakeHarness(),
        workspace=warning_ws, queue=warning_queue,
    )
    warning_ticket = warning_queue.add(
        "failed research secure warning", repo=str(tmp_path),
        kind="research", template="research",
    )
    warning_info = warning_ws.prepare(
        warning_ticket.id, warning_ticket.title, tmp_path,
    )
    warning_ws.touch(warning_info)
    warning_worker._active_ws = warning_info
    with warning_queue.claim(warning_ticket.id) as claim:
        warning_worker._record_finished(claim, warning_info, values)
    failed = warning_queue.get(warning_ticket.id)
    assert failed is not None and failed.state == "failed"
    assert failed.error is not None
    assert "The worktree may not be safe for git:" in failed.error
    assert "secure failed" in failed.error
    assert "secure_error" in [
        event.kind for event in warning_queue.events(warning_ticket.id)
    ]


def test_question_needs_you_then_answer_resumes_with_guidance(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def first_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Which option?")

    def second_plan(request: RoleRequest) -> RoleResult:
        assert "Use option A" in request.task
        return _plan_result(request, summary="guided plan")

    worker, queue, fake = _worker(
        config,
        state,
        {
            ("lead", 0): first_plan,
            ("lead", 1): second_plan,
            ("build", 0): _touch_build(workspace),
        },
        workspace,
    )
    ticket = queue.add("ask", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert waiting.question is not None
    assert waiting.question["kind"] == "question"
    assert waiting.question["question"] == "Which option?"
    assert waiting.question["interrupt_id"]
    assert [request.role for request in fake.requests] == ["lead"]

    queue.answer(ticket.id, "Use option A")
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.generation == 0
    lead_requests = [request for request in fake.requests if request.role == "lead"]
    assert len(lead_requests) == 2
    assert "Use option A" in lead_requests[-1].task
    assert lead_requests[-1].session_id.endswith("-lead-0-1")


def test_pending_interrupt_without_matching_answer_does_not_rerun_models(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    fake_holder: dict[str, FakeHarness] = {}

    def first_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Which option?")

    worker, queue, fake = _worker(
        config,
        state,
        {("lead", 0): first_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    fake_holder["fake"] = fake
    ticket = queue.add("waiting", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert len(fake.requests) == 1
    import sqlite3
    with sqlite3.connect(state / "queue.db") as conn:
        conn.execute(
            "UPDATE tickets SET state = 'queued', answer_json = NULL WHERE id = ?",
            (ticket.id,),
        )
    assert worker.run("once") == 0
    again = queue.get(ticket.id)
    assert again is not None
    assert again.state == "needs_you"
    assert again.question is not None
    assert again.question["interrupt_id"] == waiting.question["interrupt_id"]
    assert len(fake.requests) == 1


def test_answer_resumes_from_checkpoint_without_rerunning_plan(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def build_no_change(request: RoleRequest) -> RoleResult:
        return _report_result(request)

    def build_with_change(request: RoleRequest) -> RoleResult:
        assert "add a change" in request.task
        workspace.touch()
        return _report_result(request, files_changed=["changed.txt"])

    worker, queue, fake = _worker(
        config,
        state,
        {
            ("build", 0): build_no_change,
            ("build", 1): build_with_change,
        },
        workspace,
    )
    ticket = queue.add("no changes", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert waiting.question is not None
    assert waiting.question["kind"] == "no_changes"
    assert [request.role for request in fake.requests] == ["lead", "build"]

    queue.answer(ticket.id, "add a change")
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert len([request for request in fake.requests if request.role == "lead"]) == 1
    assert len([request for request in fake.requests if request.role == "build"]) == 2


def test_stale_answer_is_not_consumed(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def plan_one(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="First question?")

    def plan_two(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Second question?")

    worker, queue, fake = _worker(
        config,
        state,
        {
            ("lead", 0): plan_one,
            ("lead", 1): plan_two,
            ("build", 0): _touch_build(workspace),
        },
        workspace,
    )
    ticket = queue.add("stale", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    first = queue.get(ticket.id)
    assert first is not None and first.question is not None
    first_id = first.question["interrupt_id"]
    queue.answer(ticket.id, "go")
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "needs_you"
    assert after.question is not None
    assert after.question["question"] == "Second question?"
    assert after.question["interrupt_id"] != first_id
    assert after.answer is None
    lead_calls = [request for request in fake.requests if request.role == "lead"]
    assert len(lead_calls) == 2


def test_retry_of_finished_failed_graph_starts_new_generation(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Continue?")

    worker1, queue, fake1 = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("retry", repo=str(tmp_path / "repo"))
    assert worker1.run("once") == 0
    queue.answer(ticket.id, "abandon")
    assert worker1.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.error == "abandoned by user"
    assert failed.generation == 0
    assert len(fake1.requests) == 1

    queue.retry(ticket.id)
    worker2, _queue2, fake2 = _worker(
        config,
        state,
        {("build", 0): _touch_build(workspace)},
        workspace,
    )
    assert worker2.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.generation == 1
    plan_requests = [request for request in fake2.requests if request.role == "lead"]
    assert len(plan_requests) == 1
    assert "-g1-lead-" in plan_requests[0].session_id


def test_cancel_while_running_ends_cancelled(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    ticket = queue.add("cancel me", repo=str(tmp_path / "repo"))

    def cancel_build(request: RoleRequest) -> RoleResult:
        queue.cancel(ticket.id)
        workspace.touch()
        return _report_result(request, files_changed=["changed.txt"])

    fake = FakeHarness(script={("build", 0): cancel_build})
    worker = Worker(config, state, harness=fake, workspace=workspace, queue=queue)
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "cancelled"
    assert "review" not in [request.role for request in fake.requests]


def test_cancel_after_integration_is_ignored(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    ticket = queue.add("cancel late", repo=str(tmp_path / "repo"))
    original = graph._after_side_effects

    def hook(node: str) -> None:
        original(node)
        if node == "integrate":
            queue.cancel(ticket.id)

    monkeypatch.setattr(graph, "_after_side_effects", hook)
    fake = FakeHarness(script={("build", 0): _touch_build(workspace)})
    worker = Worker(config, state, harness=fake, workspace=workspace, queue=queue)
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result is not None
    assert after.result["status"] == "integrated"
    assert after.cancel_requested is True


def test_providers_unavailable_releases_then_needs_you_after_limit(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        """
[harness]
limit_cooldown_s = 1

[limits]
limit_waits = 1

[roles.lead]
models = ["opencode-go/glm-5.3"]
""",
    )
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    ticket = queue.add("limits", repo=str(tmp_path / "repo"))

    fake1 = FakeHarness(script={("lead", 0): _limit_result})
    worker1 = Worker(config, state, harness=fake1, workspace=workspace, queue=queue)
    assert worker1.run("once") == 0
    queued = queue.get(ticket.id)
    assert queued is not None
    assert queued.state == "queued"
    assert queued.waits == 1
    assert queued.not_before is not None

    fake2 = FakeHarness(script={("lead", 0): _limit_result})
    worker2 = Worker(config, state, harness=fake2, workspace=workspace, queue=queue)
    assert worker2.run("once") == 0
    assert fake2.requests == []
    assert queue.get(ticket.id).state == "queued"

    not_before = datetime.fromisoformat(queued.not_before)
    wait = (not_before - datetime.now(timezone.utc)).total_seconds()
    if wait > 0:
        time.sleep(wait + 0.05)

    fake3 = FakeHarness(script={("lead", 0): _limit_result})
    worker3 = Worker(config, state, harness=fake3, workspace=workspace, queue=queue)
    assert worker3.run("once") == 0
    asked = queue.get(ticket.id)
    assert asked is not None
    assert asked.state == "needs_you"
    assert asked.question is not None
    assert asked.question["interrupt_id"] is None
    assert "answer anything to retry, or cancel the ticket" in asked.question["question"]

    queue.answer(ticket.id, "try again")
    fake4 = FakeHarness(script={("build", 0): _touch_build(workspace)})
    worker4 = Worker(config, state, harness=fake4, workspace=workspace, queue=queue)
    assert worker4.run("once") == 0
    done = queue.get(ticket.id)
    assert done is not None
    assert done.state == "done"


def _signal_worker_target(path: str, state_dir: str, ready) -> None:
    config = load(path, os.environ)
    workspace = FakeWorkspace()

    def block_build(request: RoleRequest) -> RoleResult:
        ready.set()
        time.sleep(30)
        return _report_result(request)

    fake = FakeHarness(script={("build", 0): block_build})
    worker = Worker(config, Path(state_dir), harness=fake, workspace=workspace)
    worker.run("once")


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_releases_ticket_to_queued(tmp_path: Path, sig: int) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    path = tmp_path / "config.toml"
    queue = _queue(config, state)
    ticket = queue.add("signal", repo=str(tmp_path / "repo"))
    ctx = mp.get_context("spawn")
    ready = ctx.Event()
    process = ctx.Process(
        target=_signal_worker_target, args=(str(path), str(state), ready),
    )
    process.start()
    try:
        assert ready.wait(30)
        running = queue.get(ticket.id)
        assert running is not None and running.state == "running"
        os.kill(process.pid, sig)
        process.join(15)
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
    assert process.exitcode is not None
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    assert after.error is None
    assert after.cancel_requested is False


class _RecordingFakeWorkspace(FakeWorkspace):
    def __init__(self, log_path: str) -> None:
        super().__init__()
        self.log_path = log_path

    def _log(self, line: str) -> None:
        fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.write(fd, (line + "\n").encode("utf-8"))
        os.close(fd)

    def prepare(self, ticket_id: str, title: str, repo: Path):
        info = super().prepare(ticket_id, title, repo)
        self._log(f"prepare:{info.path}")
        return info

    def integrate(self, ws):
        result = super().integrate(ws)
        self._log(f"integrate:{result.status}:{result.sha}")
        return result

    def cleanup(self, ws, sha: str) -> None:
        self._log(f"cleanup:{sha}")
        super().cleanup(ws, sha)


def _kill_worker_target(
    path: str, state_dir: str, log_path: str, kill_node: str,
) -> None:
    config = load(path, os.environ)
    workspace = _RecordingFakeWorkspace(log_path)

    def build(request: RoleRequest) -> RoleResult:
        workspace.touch()
        return _report_result(request, files_changed=["changed.txt"])

    fake = FakeHarness(script={("build", 0): build})

    def hook(node: str) -> None:
        if node == kill_node:
            os.kill(os.getpid(), signal.SIGKILL)

    graph._after_side_effects = hook
    worker = Worker(config, Path(state_dir), harness=fake, workspace=workspace)
    worker.run("once")


def _finish_worker_target(path: str, state_dir: str, log_path: str) -> None:
    config = load(path, os.environ)
    workspace = _RecordingFakeWorkspace(log_path)

    def build(request: RoleRequest) -> RoleResult:
        workspace.touch()
        return _report_result(request, files_changed=["changed.txt"])

    fake = FakeHarness(script={("build", 0): build})
    worker = Worker(config, Path(state_dir), harness=fake, workspace=workspace)
    worker.run("once")


@pytest.mark.parametrize("kill_node", ["prepare", "plan", "build"])
def test_sigkill_mid_node_then_second_worker_finishes_once(
    tmp_path: Path, kill_node: str,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    path = tmp_path / "config.toml"
    log_path = tmp_path / "calls.log"
    queue = _queue(config, state)
    ticket = queue.add("kill", repo=str(tmp_path / "repo"))
    ctx = mp.get_context("spawn")
    killer = ctx.Process(
        target=_kill_worker_target,
        args=(str(path), str(state), str(log_path), kill_node),
    )
    killer.start()
    killer.join(30)
    if killer.is_alive():
        killer.kill()
        killer.join(5)
    assert killer.exitcode == -signal.SIGKILL

    finisher = ctx.Process(
        target=_finish_worker_target,
        args=(str(path), str(state), str(log_path)),
    )
    finisher.start()
    finisher.join(60)
    if finisher.is_alive():
        finisher.kill()
        finisher.join(5)
    assert finisher.exitcode == 0

    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    prepare_paths = {line.split(":", 1)[1] for line in lines if line.startswith("prepare:")}
    integrations = [line for line in lines if line.startswith("integrate:integrated:")]
    assert len(prepare_paths) == 1
    assert len(integrations) == 1


def _drain_worker_target(path: str, state_dir: str, log_path: str) -> None:
    config = load(path, os.environ)
    workspace = FakeWorkspace()

    def build(request: RoleRequest) -> RoleResult:
        workspace.touch()
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.write(fd, (request.ticket_id + "\n").encode("utf-8"))
        os.close(fd)
        return _report_result(request, files_changed=["changed.txt"])

    script = {("build", index): build for index in range(10)}
    fake = FakeHarness(script=script)
    worker = Worker(config, Path(state_dir), harness=fake, workspace=workspace)
    worker.run("drain")


def test_two_workers_five_tickets_each_runs_once(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    path = tmp_path / "config.toml"
    log_path = tmp_path / "runs.log"
    queue = _queue(config, state)
    tickets = [
        queue.add(f"ticket {index}", repo=str(tmp_path / "repo"))
        for index in range(5)
    ]
    ctx = mp.get_context("spawn")
    processes = [
        ctx.Process(
            target=_drain_worker_target, args=(str(path), str(state), str(log_path)),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(90)
        if process.is_alive():
            process.kill()
            process.join(5)
    assert [process.exitcode for process in processes] == [0, 0]
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    assert sorted(lines) == sorted(ticket.id for ticket in tickets)
    for ticket in tickets:
        after = queue.get(ticket.id)
        assert after is not None
        assert after.state == "done"


def test_unexpected_exception_is_failed_with_redacted_log(
    tmp_path: Path, monkeypatch,
) -> None:
    secret = "super-secret-value-12345"
    monkeypatch.setenv("OPENCODE_API_KEY", secret)
    config = _config(tmp_path)
    state = tmp_path / "state"

    class ExplodingWorkspace(FakeWorkspace):
        def prepare(self, ticket_id: str, title: str, repo: Path):
            raise RuntimeError(f"boom {secret}")

    workspace = ExplodingWorkspace()
    worker, queue, _fake = _worker(config, state, {}, workspace)
    ticket = queue.add("explode", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error is not None
    assert "\n" not in after.error
    assert secret not in after.error
    log_files = list((state / "logs").glob("*.log"))
    assert len(log_files) == 1
    log_file = log_files[0]
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    log_text = log_file.read_text(encoding="utf-8")
    assert "Traceback" in log_text
    assert secret not in log_text
    assert "[REDACTED:OPENCODE_API_KEY]" in log_text


def test_cleanup_error_does_not_undo_done(tmp_path: Path) -> None:
    class BadCleanupWorkspace(FakeWorkspace):
        def cleanup(self, ws, sha: str) -> None:
            raise RuntimeError("cleanup exploded")

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = BadCleanupWorkspace()
    worker, queue, _fake = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("cleanup", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert "cleanup_error" in kinds


def test_repo_sandbox_settings_keep_global_network_and_add_paths(
    tmp_path: Path,
) -> None:
    repo_plain = str(tmp_path / "plain-repo")
    repo_override = str(tmp_path / "override-repo")
    repo_unlisted = str(tmp_path / "unlisted-repo")
    path = tmp_path / "config.toml"
    path.write_text(
        f"""
[sandbox]
mode = "off"
network = true
extra_ro_paths = ["/opt/global-tool"]

[repos.{json.dumps(repo_plain)}]
checks = ["true"]

[repos.{json.dumps(repo_override)}]
checks = ["true"]
network = false
extra_ro_paths = ["/opt/repo-tool"]
""",
        encoding="utf-8",
    )
    config = load(path, _env(tmp_path))
    assert config.repos[repo_plain].network is None
    assert config.repos[repo_plain].extra_ro_paths == ()
    app = App(
        config,
        tmp_path / "state",
        workspace=FakeWorkspace(),
        env=_env(tmp_path),
    )
    plain = app._sandbox_settings(repo_plain)
    assert plain.network is True
    assert plain.extra_ro_paths == ("/opt/global-tool",)
    override = app._sandbox_settings(repo_override)
    assert override.network is False
    assert override.extra_ro_paths == ("/opt/global-tool", "/opt/repo-tool")
    unlisted = app._sandbox_settings(repo_unlisted)
    assert unlisted.network is True
    assert unlisted.extra_ro_paths == ("/opt/global-tool",)


def test_harness_native_filters_claude_code_models(tmp_path: Path) -> None:
    config = _config(tmp_path)
    app = App(
        config,
        tmp_path / "state",
        harness="native",
        workspace=FakeWorkspace(),
        env=_env(tmp_path),
    )
    assert [str(model) for model in app._role_models["lead"]] == [
        "opencode-go/glm-5.3",
    ]
    assert [str(model) for model in app._role_models["security"]] == [
        "opencode-go/step-5",
    ]
    assert [str(model) for model in app._role_models["build"]] == [
        "opencode-go/deepseek-v4.1-flash",
    ]
    assert app.primary_models["lead"].model == "glm-5.3"
    chain = app.role_harnesses["lead"].chain
    assert [ref.provider for ref, _harness in chain] == ["opencode-go"]


def test_harness_with_no_models_left_is_a_clear_error(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        '[roles.build]\nmodels = ["opencode-go/deepseek-v4.1-flash"]\n',
    )
    with pytest.raises(AppError) as excinfo:
        App(
            config,
            tmp_path / "state",
            harness="claude-code",
            workspace=FakeWorkspace(),
            env=_env(tmp_path),
        )
    message = str(excinfo.value)
    assert "claude-code" in message
    assert "leaves role" in message
    assert "no models" in message


def test_registered_but_unused_harness_replaces_everything(
    tmp_path: Path, monkeypatch,
) -> None:
    module = types.ModuleType("custom_test_harness_module")

    def create(provider, settings, deps):
        return FakeHarness()

    module.create = create  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "custom_test_harness_module", module)
    path = tmp_path / "config.toml"
    path.write_text(
        """
[sandbox]
mode = "off"

[harnesses]
custom-test = "custom_test_harness_module:create"
""",
        encoding="utf-8",
    )
    config = load(path, _env(tmp_path))
    app = App(
        config,
        tmp_path / "state",
        harness="custom-test",
        workspace=FakeWorkspace(),
        env=_env(tmp_path),
    )
    assert all(
        isinstance(harness, FakeHarness)
        for harness in app._provider_harnesses.values()
    )
    assert len(app.role_harnesses["lead"].chain) == 2


def test_access_above_harness_max_access_is_refused(tmp_path: Path) -> None:
    class ReadOnlyHarness(FakeHarness):
        def capabilities(self) -> Capabilities:
            return Capabilities(
                enforces_access=True,
                sandboxed=True,
                resume=True,
                usage=True,
                max_access=Access.READ,
            )

    config = _config(tmp_path)
    with pytest.raises(AppError) as excinfo:
        App(
            config,
            tmp_path / "state",
            harness=ReadOnlyHarness(),
            workspace=FakeWorkspace(),
            env=_env(tmp_path),
        )
    message = str(excinfo.value).lower()
    assert "build" in message
    assert "write" in message
    assert "read" in message


def test_fallback_down_until_shared_and_max_access(tmp_path: Path) -> None:
    shared: dict[str, float] = {}
    request = RoleRequest(
        ticket_id="t-abcdef01",
        role="build",
        instructions="test",
        task="task",
        cwd=tmp_path,
        access=Access.WRITE,
        output=Output.REPORT,
        session_id="t-abcdef01-g0-build-0-0",
        model=ModelRef("opencode-go", "m1"),
    )
    limit_fake = FakeHarness(script={("build", 0): _limit_result})
    first = FallbackHarness(
        [(ModelRef("opencode-go", "m1"), limit_fake)],
        1,
        600,
        down_until=shared,
        clock=lambda: 100.0,
    )
    result = first.run(request)
    assert result.status is Status.LIMIT
    assert shared["opencode-go"] == 700.0

    ok_fake = FakeHarness()
    second = FallbackHarness(
        [(ModelRef("opencode-go", "m2"), ok_fake)],
        1,
        600,
        down_until=shared,
        clock=lambda: 100.0,
    )
    result2 = second.run(request)
    assert result2.status is Status.LIMIT
    assert ok_fake.requests == []

    class ReadOnlyHarness(FakeHarness):
        def capabilities(self) -> Capabilities:
            return Capabilities(
                enforces_access=True,
                sandboxed=True,
                resume=True,
                usage=True,
                max_access=Access.READ,
            )

    mixed = FallbackHarness(
        [
            (ModelRef("opencode-go", "m1"), FakeHarness()),
            (ModelRef("other", "m2"), ReadOnlyHarness()),
        ],
        1,
        600,
        down_until={},
    )
    assert mixed.capabilities().max_access is Access.READ


def test_provider_cooldown_is_shared_across_roles_and_clock(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        """
[harness]
limit_cooldown_s = 600

[roles.lead]
models = ["opencode-go/glm-5.3"]

[roles.build]
models = ["opencode-go/glm-5.3"]
""",
    )
    now = [100.0]
    workspace = FakeWorkspace()
    fake = FakeHarness(script={
        ("lead", 0): _limit_result,
        ("lead", 1): lambda request: _plan_result(request),
        ("build", 0): lambda request: _report_result(request),
    })
    app = App(
        config,
        tmp_path / "state",
        harness=fake,
        workspace=workspace,
        env=_env(tmp_path),
        clock=lambda: now[0],
    )

    def request_for(role: str) -> RoleRequest:
        role_config = config.roles[role]
        model = ModelRef(
            role_config.models[0].provider,
            role_config.models[0].model,
            role_config.effort,
        )
        return RoleRequest(
            ticket_id="t-abcdef01",
            role=role,
            instructions="test",
            task="task",
            cwd=tmp_path,
            access=role_config.access,
            output=role_config.output,
            session_id=f"t-abcdef01-g0-{role}-0-0",
            model=model,
        )

    lead_result = app.role_harnesses["lead"].run(request_for("lead"))
    assert lead_result.status is Status.LIMIT
    assert len(fake.requests) == 1
    build_result = app.role_harnesses["build"].run(request_for("build"))
    assert build_result.status is Status.LIMIT
    assert len(fake.requests) == 1
    now[0] += 601
    build_after = app.role_harnesses["build"].run(request_for("build"))
    assert build_after.status is Status.OK
    assert len(fake.requests) == 2


def test_unexpected_surrogate_exception_does_not_kill_worker_or_lose_other_tickets(
    tmp_path: Path,
) -> None:
    from factory_graph.contracts import WorkspaceError

    config = _config(tmp_path)
    state = tmp_path / "state"
    queue = _queue(config, state)
    bad = queue.add("bad path", repo=str(tmp_path / "repo"), priority="high")
    innocent = queue.add("innocent", repo=str(tmp_path / "repo"), priority="low")

    class SurrogateWorkspace(FakeWorkspace):
        def prepare(self, ticket_id: str, title: str, repo: Path):
            if ticket_id == bad.id:
                raise WorkspaceError("bad path \udcff/.git")
            return super().prepare(ticket_id, title, repo)

    workspace = SurrogateWorkspace()
    fake = FakeHarness(script={("build", 0): _touch_build(workspace)})
    worker = Worker(config, state, harness=fake, workspace=workspace, queue=queue)
    assert worker.run("drain") == 0
    failed = queue.get(bad.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.error is not None
    assert "WorkspaceError" not in failed.error
    assert "\udcff" not in failed.error
    assert "\\udcff" in failed.error
    ok = queue.get(innocent.id)
    assert ok is not None
    assert ok.state == "done"
    logs = list((state / "logs").glob("*.log"))
    assert logs
    for log in logs:
        log.read_text(encoding="utf-8")
        assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_worker_progress_line_removes_terminal_controls(
    tmp_path: Path, capsys,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, _queue_obj, _fake = _worker(config, state, {}, workspace)
    worker._print_progress("t-12345678", {"evil\x1b]52;c;x\x07\nrow\tcell": {}})
    captured = capsys.readouterr().out
    assert "\x1b" not in captured
    assert "\x07" not in captured
    assert "\t" not in captured
    assert len(captured.splitlines()) == 1
    assert "evil" in captured and "row" in captured


def test_graph_deps_redact_and_sdk_auth_tokens_taken_and_used(
    tmp_path: Path, monkeypatch,
) -> None:
    secret = "surrogate-test-secret-0001"
    monkeypatch.setenv("OPENCODE_API_KEY", secret)
    config = _config(tmp_path)
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("redact", repo=str(tmp_path / "repo"))
    app = App(
        config, state, workspace=FakeWorkspace(), queue=queue, env=_env(tmp_path),
    )
    deps = app.graph_deps(ticket)
    assert deps.redact(secret) == "[REDACTED:OPENCODE_API_KEY]"
    assert deps.redact(secret) == app.redact(secret)

    sdk_path = tmp_path / "sdk.toml"
    sdk_path.write_text(
        '[sandbox]\nmode = "off"\n[providers.anthropic]\ncredentials = "sdk"\n',
        encoding="utf-8",
    )
    sdk_config = load(sdk_path, _env(tmp_path))
    provider = sdk_config.providers["anthropic"]
    assert provider.credentials == "sdk"
    assert provider.api_key_env is None

    import factory_graph.harness.models as models
    from factory_graph.harness import native
    from factory_graph.contracts import DiffResult, HarnessDeps

    calls: list[tuple[Any, Any]] = []

    class FakeAnthropicClient:
        def __init__(self, api_key=None, *, auth_token=None, base_url=None, **kwargs):
            calls.append((api_key, auth_token))

    monkeypatch.setattr(models, "AnthropicClient", FakeAnthropicClient)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sdk-api-key-secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sdk-auth-token-secret")
    sdk_app = App(
        sdk_config,
        tmp_path / "sdk-state",
        workspace=FakeWorkspace(),
        env=_env(tmp_path),
    )
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "ANTHROPIC_AUTH_TOKEN" not in os.environ
    assert sdk_app.secrets.has("ANTHROPIC_API_KEY")
    assert sdk_app.secrets.has("ANTHROPIC_AUTH_TOKEN")
    assert sdk_app.redact("sdk-api-key-secret") == "[REDACTED:ANTHROPIC_API_KEY]"
    assert sdk_app.redact("sdk-auth-token-secret") == "[REDACTED:ANTHROPIC_AUTH_TOKEN]"
    sdk_deps = HarnessDeps(
        state_dir=tmp_path / "sdk-state",
        secret=sdk_app.secrets.get,
        redact=sdk_app.secrets.redact,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=object(),  # type: ignore[arg-type]
    )
    harness = native.create("anthropic", dict(provider), sdk_deps)
    client = harness.client_for(ModelRef("anthropic", "m"))  # type: ignore[attr-defined]
    assert isinstance(client, FakeAnthropicClient)
    assert calls[-1] == ("sdk-api-key-secret", None)

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "only-token-secret")
    token_app = App(
        sdk_config,
        tmp_path / "sdk-token-state",
        workspace=FakeWorkspace(),
        env=_env(tmp_path),
    )
    assert not token_app.secrets.has("ANTHROPIC_API_KEY")
    assert token_app.secrets.has("ANTHROPIC_AUTH_TOKEN")
    token_deps = HarnessDeps(
        state_dir=tmp_path / "sdk-token-state",
        secret=token_app.secrets.get,
        redact=token_app.secrets.redact,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=object(),  # type: ignore[arg-type]
    )
    token_harness = native.create("anthropic", dict(provider), token_deps)
    token_client = token_harness.client_for(ModelRef("anthropic", "m"))  # type: ignore[attr-defined]
    assert isinstance(token_client, FakeAnthropicClient)
    assert calls[-1] == (None, "only-token-secret")


def _init_race_target(path: str, state_dir: str, start, results) -> None:
    try:
        start.wait(30)
        config = load(path, os.environ)
        queue = TicketQueue(
            state_dir,
            config.limits.followups_per_ticket,
            config.limits.followup_depth,
            crash_claims=config.limits.crash_claims,
        )
        worker = Worker(
            config,
            Path(state_dir),
            harness=FakeHarness(),
            workspace=FakeWorkspace(),
            queue=queue,
        )
        with worker._checkpointer():
            pass
        results.put("ok")
    except BaseException as exc:
        results.put(f"{type(exc).__name__}: {exc}")


def test_concurrent_initialization_of_empty_state_dir_many_times(
    tmp_path: Path,
) -> None:
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("fork start method is not available")
    config = _config(tmp_path)
    path = tmp_path / "config.toml"
    ctx = mp.get_context("fork")
    for iteration in range(12):
        state = tmp_path / f"race-{iteration}"
        start = ctx.Event()
        results = ctx.Queue()
        processes = [
            ctx.Process(
                target=_init_race_target,
                args=(str(path), str(state), start, results),
            )
            for _ in range(4)
        ]
        for process in processes:
            process.start()
        start.set()
        outcomes = [results.get(timeout=60) for _ in processes]
        for process in processes:
            process.join(30)
        assert outcomes == ["ok"] * 4, f"iteration {iteration}: {outcomes}"
        assert (state / "queue.db").exists()
        assert (state / "checkpoints.db").exists()
        assert (state / "locks" / "init.lock").exists()


def test_app_error_in_worker_has_no_exception_class_name(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"

    class FailingWorkspace(FakeWorkspace):
        def prepare(self, ticket_id: str, title: str, repo: Path):
            raise AppError("cannot wire this ticket")

    workspace = FailingWorkspace()
    worker, queue, _fake = _worker(config, state, {}, workspace)
    ticket = queue.add("app error", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error == "cannot wire this ticket"
    assert "AppError" not in (after.error or "")


def test_retry_requested_survives_priority_and_aborts_merge_before_new_generation(
    tmp_path: Path,
) -> None:
    class MergeWorkspace(FakeWorkspace):
        def __init__(self) -> None:
            super().__init__()
            self.aborts = 0
            self.aborted = False

        def abort_merge(self, ws) -> None:
            self.aborts += 1
            self.aborted = True

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = MergeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Continue?")

    worker1, queue, fake1 = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("retry flag", repo=str(tmp_path / "repo"))
    assert worker1.run("once") == 0
    queue.answer(ticket.id, "abandon")
    assert worker1.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    assert failed.generation == 0

    queue.retry(ticket.id)
    queue.set_priority(ticket.id, "high")
    retried = queue.get(ticket.id)
    assert retried is not None and retried.retry_requested is True

    def check_aborted_build(request: RoleRequest) -> RoleResult:
        assert workspace.aborted is True
        workspace.touch()
        return _report_result(request, files_changed=["changed.txt"])

    worker2, _queue2, fake2 = _worker(
        config,
        state,
        {("build", 0): check_aborted_build},
        workspace,
    )
    assert worker2.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.generation == 1
    assert after.retry_requested is False
    assert workspace.aborts == 1
    assert any(request.role == "lead" for request in fake2.requests)


def test_worker_does_not_start_new_generation_when_finished_run_landed(
    tmp_path: Path,
) -> None:
    from factory_graph.contracts import IntegrationResult

    class FlakyIntegrationWorkspace(FakeWorkspace):
        def __init__(self) -> None:
            super().__init__()
            self.integrated = False
            self.sha = "a" * 40

        def integrate(self, ws):
            return IntegrationResult(status="integrated", sha=self.sha, detail="")

        def is_integrated(self, ws, sha: str) -> bool:
            return self.integrated and sha == self.sha

        def cleanup(self, ws, sha: str) -> None:
            return None

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FlakyIntegrationWorkspace()
    first_worker, queue, fake1 = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("landed retry", repo=str(tmp_path / "repo"))
    assert first_worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.generation == 0

    workspace.integrated = True
    queue.retry(ticket.id)
    second_worker, _queue2, fake2 = _worker(config, state, {}, workspace)
    assert second_worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.generation == 0
    assert fake2.requests == []


def test_stale_answer_with_wrong_interrupt_id_is_not_resumed(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Question?")

    worker, queue, fake = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("guard", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None and waiting.question is not None
    import sqlite3
    with sqlite3.connect(state / "queue.db") as conn:
        conn.execute(
            "UPDATE tickets SET state = 'queued', answer_json = ? WHERE id = ?",
            (json.dumps({"interrupt_id": "wrong-id", "text": "stale"}), ticket.id),
        )
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "needs_you"
    assert after.question is not None
    assert after.question["interrupt_id"] == waiting.question["interrupt_id"]
    assert len(fake.requests) == 1


def test_runs_are_preserved_for_waiting_and_failed_tickets(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Continue?")

    worker, queue, _fake = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("runs", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert isinstance(waiting.result, dict)
    assert waiting.result["runs"]
    assert waiting.result["runs"][0]["role"] == "lead"

    queue.answer(ticket.id, "abandon")
    assert worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None
    assert failed.state == "failed"
    assert isinstance(failed.result, dict)
    assert failed.result["runs"]
    assert failed.result["runs"][0]["role"] == "lead"


def test_permanent_provider_error_asks_at_once_and_names_setup(
    tmp_path: Path, capsys,
) -> None:
    from factory_graph.graph import ProvidersUnavailable

    class PermanentUnavailable(ProvidersUnavailable):
        def __init__(self, reason: str) -> None:
            RuntimeError.__init__(self, reason)
            self.reason = reason
            self.permanent = True

    class UnavailableWorkspace(FakeWorkspace):
        def prepare(self, ticket_id: str, title: str, repo: Path):
            raise PermanentUnavailable("API key OPENCODE_API_KEY is not set")

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = UnavailableWorkspace()
    worker, queue, _fake = _worker(config, state, {}, workspace)
    ticket = queue.add("permanent", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "needs_you"
    assert after.waits == 0
    assert after.question is not None
    question = after.question["question"]
    assert "OPENCODE_API_KEY" in question
    lowered = question.lower()
    assert "log in" in lowered
    assert "restart the worker" in lowered
    assert "answer anything to retry, or cancel the ticket" in question
    captured = capsys.readouterr().out
    assert "OPENCODE_API_KEY" in captured


def test_provider_wait_reason_stored_printed_and_shown_in_cli(
    tmp_path: Path, capsys,
) -> None:
    config = _config(
        tmp_path,
        """
[harness]
limit_cooldown_s = 600

[limits]
limit_waits = 24

[roles.lead]
models = ["opencode-go/glm-5.3"]
""",
    )
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, queue, _fake = _worker(
        config, state, {("lead", 0): _limit_result}, workspace,
    )
    ticket = queue.add("waiting reason", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    assert after.not_before is not None
    released = [
        event for event in queue.events(ticket.id) if event.kind == "released"
    ]
    assert released
    assert "provider at limit" in released[-1].data["reason"]
    captured = capsys.readouterr().out
    assert "providers unavailable" in captured
    assert "provider at limit" in captured


def test_unused_worker_methods_removed() -> None:
    assert not hasattr(Worker, "run_drain")
    assert not hasattr(Worker, "run_forever")


def test_dead_end_graph_with_retry_requested_starts_new_generation(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    worker, queue, _fake = _worker(config, state, {}, workspace)
    ticket = queue.add("dead end", repo=str(tmp_path / "repo"))
    deps = worker.app.graph_deps(ticket)
    with worker._checkpointer() as saver:
        compiled = graph.build_graph(deps, saver)
        dead_state = graph.initial_state(
            ticket.id, 0, ticket.title, ticket.details, ticket.repo or "", [],
        )
        compiled.update_state(
            graph.thread_config(ticket.id, 0), dead_state, as_node="finish",
        )
    with worker._checkpointer() as saver:
        compiled = graph.build_graph(deps, saver)
        snapshot = compiled.get_state(graph.thread_config(ticket.id, 0))
        assert snapshot.values
        assert tuple(snapshot.next or ()) == ()
        assert graph.outcome(snapshot.values) is None

    assert worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.generation == 0

    queue.retry(ticket.id)
    worker2, _queue2, fake2 = _worker(
        config,
        state,
        {("build", 0): _touch_build(workspace)},
        workspace,
    )
    assert worker2.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.generation == 1
    assert after.retry_requested is False
    assert any(request.role == "build" for request in fake2.requests)


class _SecureFakeWorkspace(FakeWorkspace):
    def __init__(self, moved=("nested/.git",), fail: bool = False) -> None:
        super().__init__()
        self.moved = tuple(moved)
        self.fail = fail
        self.calls = 0

    def secure(self, ws):
        self.calls += 1
        if self.fail:
            raise RuntimeError("secure failed")
        return self.moved


def test_worker_secures_workspace_before_stopping_outcomes(
    tmp_path: Path, capsys,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = _SecureFakeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Continue?")

    worker, queue, _fake = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("secure me", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None and waiting.state == "needs_you"
    events = queue.events(ticket.id)
    kinds = [event.kind for event in events]
    assert "secured" in kinds
    secured = next(event for event in events if event.kind == "secured")
    assert secured.data["moved"] == ["nested/.git"]
    assert kinds.index("secured") < kinds.index("needs_you")
    assert workspace.calls == 1

    queue.answer(ticket.id, "abandon")
    assert worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    assert workspace.calls == 2
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert kinds.index("secured") < len(kinds) - 1 - kinds[::-1].index("failed")

    error_ws = _SecureFakeWorkspace(fail=True)
    error_worker, error_queue, _fake2 = _worker(
        config,
        tmp_path / "error-state",
        {("lead", 0): question_plan},
        error_ws,
    )
    error_ticket = error_queue.add("secure error", repo=str(tmp_path / "repo"))
    assert error_worker.run("once") == 0
    after_error = error_queue.get(error_ticket.id)
    assert after_error is not None
    assert after_error.state == "needs_you"
    assert after_error.question is not None
    warning = after_error.question["context"]["warning"]
    assert "The worktree may not be safe for git:" in warning
    assert "secure failed" in warning
    assert warning.endswith("Do not run git there.")
    error_kinds = [event.kind for event in error_queue.events(error_ticket.id)]
    assert "secure_error" in error_kinds
    assert error_kinds.index("secure_error") < error_kinds.index("needs_you")

    done_ws = _SecureFakeWorkspace()
    done_worker, done_queue, _fake3 = _worker(
        config,
        tmp_path / "done-state",
        {("build", 0): _touch_build(done_ws)},
        done_ws,
    )
    done_ticket = done_queue.add("done secure skip", repo=str(tmp_path / "repo"))
    assert done_worker.run("once") == 0
    assert done_queue.get(done_ticket.id).state == "done"
    assert done_ws.calls == 0


def _kill_before_failed_target(config_path: str, state_dir: str) -> None:
    from factory_graph.queue import Claim as QClaim

    original = QClaim.failed

    def crash(self, error, result=None):
        os.kill(os.getpid(), signal.SIGKILL)

    QClaim.failed = crash
    config = load(config_path, os.environ)
    Worker(
        config,
        Path(state_dir),
        harness=FakeHarness(),
        workspace=FakeWorkspace(),
    ).run("once")


def test_resumed_retry_clears_flag_when_it_asks(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def question_plan(request: RoleRequest) -> RoleResult:
        return _plan_result(request, question="Continue?")

    worker, queue, _fake = _worker(
        config,
        state,
        {("lead", 0): question_plan, ("build", 0): _touch_build(workspace)},
        workspace,
    )
    ticket = queue.add("half finished", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    queue.cancel(ticket.id)
    assert queue.retry(ticket.id).retry_requested is True
    assert worker.run("once") == 0
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert waiting.retry_requested is False

    queue.answer(ticket.id, "abandon")
    ctx = mp.get_context("spawn")
    killer = ctx.Process(
        target=_kill_before_failed_target,
        args=(str(tmp_path / "config.toml"), str(state)),
    )
    killer.start()
    killer.join(60)
    if killer.is_alive():
        killer.kill()
        killer.join(5)
    assert killer.exitcode == -signal.SIGKILL
    crashed = queue.get(ticket.id)
    assert crashed is not None
    assert crashed.state == "running"
    assert crashed.retry_requested is False

    fake2 = FakeHarness()
    worker2 = Worker(
        config, state, harness=fake2, workspace=workspace, queue=queue,
    )
    assert worker2.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error == "abandoned by user"
    assert after.generation == 0
    assert fake2.requests == []


def test_provider_question_preserves_completed_lead_runs(tmp_path: Path) -> None:
    config = _config(tmp_path, "[limits]\nlimit_waits = 0\n")
    state = tmp_path / "state"
    workspace = FakeWorkspace()

    def lead_plan(request: RoleRequest) -> RoleResult:
        payload = {
            "summary": "plan product",
            "acceptance_criteria": ["acceptance"],
            "roles": ["product"],
            "build_task": "build",
            "commit_message": "commit",
            "question": None,
            "follow_ups": [],
        }
        from factory_graph.contracts import Plan
        output = Plan.model_validate(payload).model_dump(mode="json")
        return RoleResult(
            status=Status.OK,
            text="plan",
            output=output,
            session_id=request.session_id,
            usage=Usage(),
            model=request.model.model,
        )

    worker, queue, _fake = _worker(
        config,
        state,
        {("lead", 0): lead_plan, ("product", 0): _limit_result},
        workspace,
    )
    ticket = queue.add("provider ask", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "needs_you"
    assert isinstance(after.result, dict)
    runs = after.result.get("runs")
    assert isinstance(runs, list) and runs
    assert runs[0]["role"] == "lead"
    assert runs[0]["model"]


class _PrepareFailingWorkspace(FakeWorkspace):
    def __init__(self, fail_secure: bool = False) -> None:
        super().__init__()
        self.fail_secure = fail_secure
        self.calls: list[str] = []

    def prepare(self, ticket_id, title, repo):
        raise WorkspaceError("prepare refused: filter= attributes")

    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        self.calls.append(ticket_id)
        if self.fail_secure:
            raise RuntimeError("disk full")
        return ("nested/.git",)


def test_worker_secures_from_record_when_prepare_fails(tmp_path: Path) -> None:
    config = _config(tmp_path)
    workspace = _PrepareFailingWorkspace()
    worker, queue, _fake = _worker(config, tmp_path / "state", {}, workspace)
    ticket = queue.add("prepare fails", repo=str(tmp_path / "repo"))
    assert worker.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None and after.state == "failed"
    assert after.error is not None and "prepare refused" in after.error
    assert workspace.calls == [ticket.id]
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert "secured" in kinds and kinds.index("secured") < kinds.index("failed")

    failing = _PrepareFailingWorkspace(fail_secure=True)
    worker2, queue2, _fake2 = _worker(
        config, tmp_path / "state2", {}, failing,
    )
    ticket2 = queue2.add("prepare fails and secure fails", repo=str(tmp_path / "repo"))
    assert worker2.run("once") == 0
    after2 = queue2.get(ticket2.id)
    assert after2 is not None and after2.state == "failed"
    assert after2.error is not None
    assert "prepare refused" in after2.error
    assert "The worktree may not be safe for git:" in after2.error
    assert "disk full" in after2.error
    assert "Do not run git there." in after2.error
    assert failing.calls == [ticket2.id]
    assert "secure_error" in [event.kind for event in queue2.events(ticket2.id)]


class _CrashSecureWorkspace(FakeWorkspace):
    def __init__(self, fail_secure: bool = False) -> None:
        super().__init__()
        self.fail_secure = fail_secure
        self.calls: list[str] = []

    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        self.calls.append(ticket_id)
        if self.fail_secure:
            raise RuntimeError("cannot move nested .git")
        return ("nested/.git",)


def _mark_ticket_running(state: Path, ticket_id: str) -> None:
    with sqlite3.connect(state / "queue.db") as conn:
        conn.execute(
            "UPDATE tickets SET state = 'running', crashes = 0 WHERE id = ?",
            (ticket_id,),
        )


def test_worker_secures_ticket_that_reached_the_crash_limit(tmp_path: Path) -> None:
    config = _config(tmp_path, "\n[limits]\ncrash_claims = 1\n")
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("crashed", repo=str(tmp_path / "repo"))
    _mark_ticket_running(state, ticket.id)
    workspace = _CrashSecureWorkspace()
    worker = Worker(
        config, state, harness=FakeHarness(script={}),
        workspace=workspace, queue=queue,
    )
    assert worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    assert failed.error == "worker crash limit exceeded"
    assert workspace.calls == [ticket.id]
    assert "secured" in [event.kind for event in queue.events(ticket.id)]

    state2 = tmp_path / "state2"
    queue2 = _queue(config, state2)
    ticket2 = queue2.add("crashed and secure fails", repo=str(tmp_path / "repo"))
    _mark_ticket_running(state2, ticket2.id)
    workspace2 = _CrashSecureWorkspace(fail_secure=True)
    worker2 = Worker(
        config, state2, harness=FakeHarness(script={}),
        workspace=workspace2, queue=queue2,
    )
    assert worker2.run("once") == 0
    failed2 = queue2.get(ticket2.id)
    assert failed2 is not None and failed2.state == "failed"
    assert failed2.error is not None
    assert "worker crash limit exceeded" in failed2.error
    assert "The worktree may not be safe for git:" in failed2.error
    assert "cannot move nested .git" in failed2.error
    assert "Do not run git there." in failed2.error
    assert workspace2.calls == [ticket2.id]


class _CleanupExportsWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self.cleaned = 0

    def cleanup_exports(self) -> tuple[str, ...]:
        self.cleaned += 1
        return ("stale export could not be removed",)


def test_worker_cleans_export_leftovers_at_start(
    tmp_path: Path, capsys,
) -> None:
    config = _config(tmp_path)
    workspace = _CleanupExportsWorkspace()
    worker, _queue_unused, _fake = _worker(config, tmp_path / "state", {}, workspace)
    assert worker.run("once") == 0
    assert workspace.cleaned == 1
    captured = capsys.readouterr().out
    assert "leftover export cleanup failed" in captured
    assert "stale export could not be removed" in captured


def _make_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    (path / "a.txt").write_text("base\n")
    git("add", "-A")
    git("commit", "-qm", "init")
    git("branch", "dev")
    return path


def _signal_in_secure_crashed_target(config_path: str, state_dir: str, sig: int) -> None:
    real = GitWorkspace.secure_ticket

    def secure(self, ticket_id: str) -> tuple[str, ...]:
        os.kill(os.getpid(), sig)
        return real(self, ticket_id)

    GitWorkspace.secure_ticket = secure
    config = load(config_path, os.environ)
    Worker(
        config, Path(state_dir), harness=FakeHarness(script={}),
        workspace=GitWorkspace(state_dir, "dev"),
    ).run("once")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_crashed_ticket_securing_survives_worker_stop(
    tmp_path: Path, sig: int,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[sandbox]\nmode = "off"\n\n[limits]\ncrash_claims = 1\n',
        encoding="utf-8",
    )
    config = load(config_path, _env(tmp_path))
    state = tmp_path / "state"
    repo = _make_git_repo(tmp_path / "repo")
    queue = _queue(config, state)
    crashed = queue.add("crashed", repo=str(repo))
    innocent = queue.add("innocent", repo=str(repo))
    gw = GitWorkspace(state, "dev")
    info = gw.prepare(crashed.id, "x", repo)
    nested = info.path / "s" / ".git"
    nested.mkdir(parents=True)
    _mark_ticket_running(state, crashed.id)
    ctx = mp.get_context("spawn")
    process = ctx.Process(
        target=_signal_in_secure_crashed_target,
        args=(str(config_path), str(state), sig),
    )
    process.start()
    process.join(30)
    if process.is_alive():
        process.kill()
        process.join(5)
    assert process.exitcode is not None
    after_stop = queue.get(innocent.id)
    assert after_stop is not None
    assert after_stop.state == "queued"
    assert after_stop.crashes == 0

    for _ in range(2):
        worker = Worker(
            config, state, harness=FakeHarness(script={}),
            workspace=GitWorkspace(state, "dev"), queue=queue,
        )
        worker.run("once")
    failed = queue.get(crashed.id)
    assert failed is not None and failed.state == "failed"
    assert "secured" in [event.kind for event in queue.events(crashed.id)]
    assert not nested.exists()
    other = queue.get(innocent.id)
    assert other is not None
    assert "worker crash limit exceeded" not in (other.error or "")


def test_worker_warns_when_root_git_is_not_a_regular_file(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    repo = _make_git_repo(tmp_path / "repo")
    queue = _queue(config, state)
    ticket = queue.add("root git", repo=str(repo))
    gw = GitWorkspace(state, "dev")
    info = gw.prepare(ticket.id, "x", repo)
    nested = info.path / "s" / ".git"
    nested.mkdir(parents=True)
    (info.path / ".git").unlink()
    (info.path / ".git").mkdir()
    worker = Worker(
        config, state, harness=FakeHarness(script={}),
        workspace=GitWorkspace(state, "dev"), queue=queue,
    )
    assert worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    assert failed.error is not None
    assert "not a regular file" in failed.error
    assert "The worktree may not be safe for git:" in failed.error
    assert "Do not run git there." in failed.error
    assert not nested.exists()


def test_worker_records_event_for_paths_left_out_of_aborted_merge(
    tmp_path: Path,
) -> None:
    class MergeWorkspace(FakeWorkspace):
        def abort_merge(self, ws):
            return ("git~1",)

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = MergeWorkspace()
    worker, queue, _fake = _worker(
        config, state, {("build", 0): _touch_build(workspace)}, workspace,
    )
    ticket = queue.add("left out on abort", repo=str(tmp_path / "repo"))
    deps = worker.app.graph_deps(ticket)
    with worker._checkpointer() as saver:
        compiled = graph.build_graph(deps, saver)
        dead_state = graph.initial_state(
            ticket.id, 0, ticket.title, ticket.details, ticket.repo or "", [],
        )
        compiled.update_state(
            graph.thread_config(ticket.id, 0), dead_state, as_node="finish",
        )
    assert worker.run("once") == 0
    queue.retry(ticket.id)
    assert worker.run("once") == 0
    events = queue.events(ticket.id)
    left_out = [event for event in events if event.kind == "abort_left_out"]
    assert len(left_out) == 1
    assert left_out[0].data == {"paths": ["git~1"]}


def test_worker_does_not_spin_when_clearing_crashed_marker_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "\n[limits]\ncrash_claims = 1\n")
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("clear fails", repo=str(tmp_path / "repo"))
    _mark_ticket_running(state, ticket.id)
    assert queue.claim(stop_on_crash=True) is CRASH_STOP
    failed = queue.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    workspace = _CrashSecureWorkspace()
    worker = Worker(
        config, state, harness=FakeHarness(script={}),
        workspace=workspace, queue=queue,
    )

    def fail_clear(ticket_id):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(queue, "clear_crashed", fail_clear)
    assert worker._run_one() is False
    assert queue.take_crashed() == [ticket.id]
    assert workspace.calls


def test_worker_records_split_with_verified_children(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add("split parent", repo=str(tmp_path / "repo"))
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    first = queue.add_subticket(ticket.id, "split:s#0", "Part one", "details one")
    second = queue.add_subticket(ticket.id, "split:s#1", "Part two", "details two")
    children = [
        {"id": first, "title": "Part one"},
        {"id": second, "title": "Part two"},
    ]
    values = {
        "split_children": children,
        "result": {"status": "split", "reason": "too big", "children": children},
    }
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, values)
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "split"
    assert after.error is None
    assert after.result == {"status": "split", "reason": "too big", "children": children}
    assert after.start == "auto"
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert "split" in kinds and "cleanup_error" not in kinds


def test_worker_split_falls_back_to_split_reason_without_finish_result(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add("split fallback", repo=str(tmp_path / "repo"))
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    child = queue.add_subticket(ticket.id, "split:s#0", "Part one", "details")
    values = {
        "split_children": [{"id": child, "title": "Part one"}],
        "split_reason": "the lead's reason",
    }
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, values)
    after = queue.get(ticket.id)
    assert after is not None and after.state == "split"
    assert after.result == {
        "status": "split",
        "reason": "the lead's reason",
        "children": [{"id": child, "title": "Part one"}],
    }


@pytest.mark.parametrize(
    "children",
    [[], None, [{"id": "", "title": "x"}], [{"title": "x"}]],
    ids=["empty", "missing", "no-id", "no-id-key"],
)
def test_worker_refuses_split_without_children(
    tmp_path: Path, children: Any,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add("no children", repo=str(tmp_path / "repo"))
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    with queue.claim(ticket.id) as claim:
        worker._record_split(claim, ws, {
            "split_children": children,
            "result": {"status": "split", "reason": "r", "children": children},
        })
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "failed"
    assert after.error is not None and "split without children" in after.error
    assert after.state != "split"


def test_worker_refuses_split_when_child_is_missing_or_of_another_parent(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )

    missing_parent = queue.add("deleted child parent", repo=str(tmp_path / "repo"))
    missing_ws = workspace.prepare(missing_parent.id, missing_parent.title, tmp_path)
    deleted = queue.add_subticket(missing_parent.id, "split:s#0", "Part", "details")
    with queue._connect(immediate=True) as conn:
        conn.execute("DELETE FROM tickets WHERE id = ?", (deleted,))
    with queue.claim(missing_parent.id) as claim:
        worker._record_finished(claim, missing_ws, {
            "split_children": [{"id": deleted, "title": "Part"}],
            "result": {
                "status": "split", "reason": "r",
                "children": [{"id": deleted, "title": "Part"}],
            },
        })
    missing_after = queue.get(missing_parent.id)
    assert missing_after is not None and missing_after.state == "failed"
    assert missing_after.error is not None
    assert f"split recorded child {deleted} which is not in the queue" in missing_after.error

    other = queue.add("other parent", repo=str(tmp_path / "repo"))
    foreign = queue.add_subticket(other.id, "split:s#0", "Foreign part", "details")
    parent = queue.add("wrong parent", repo=str(tmp_path / "repo"))
    ws = workspace.prepare(parent.id, parent.title, tmp_path)
    with queue.claim(parent.id) as claim:
        worker._record_finished(claim, ws, {
            "split_children": [{"id": foreign, "title": "Foreign part"}],
            "result": {
                "status": "split", "reason": "r",
                "children": [{"id": foreign, "title": "Foreign part"}],
            },
        })
    after = queue.get(parent.id)
    assert after is not None and after.state == "failed"
    assert after.error is not None
    assert f"split recorded child {foreign} which is not in the queue" in after.error
    assert after.state != "split"


def test_cleanup_error_does_not_undo_split(tmp_path: Path) -> None:
    class BadDropWorkspace(FakeWorkspace):
        def drop_unchanged(self, ws: Any) -> None:
            raise RuntimeError("drop exploded")

    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = BadDropWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add("split cleanup", repo=str(tmp_path / "repo"))
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    child = queue.add_subticket(ticket.id, "split:s#0", "Part", "details")
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, {
            "split_children": [{"id": child, "title": "Part"}],
            "result": {
                "status": "split", "reason": "r",
                "children": [{"id": child, "title": "Part"}],
            },
        })
    after = queue.get(ticket.id)
    assert after is not None and after.state == "split"
    assert "cleanup_error" in [event.kind for event in queue.events(ticket.id)]


def test_worker_records_split_requested_by_queueing_the_subdivide_generation(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state)
    worker = Worker(
        config, state, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    ticket = queue.add(
        "split request", repo=str(tmp_path / "repo"), start="now",
    )
    ws = workspace.prepare(ticket.id, ticket.title, tmp_path)
    values = {
        "split_requested": {"reason": "too big for one run"},
        "result": {"status": "split_requested", "reason": "too big for one run"},
    }
    with queue.claim(ticket.id) as claim:
        worker._record_finished(claim, ws, values)
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    assert after.phase == "subdivide"
    assert after.generation == 1
    assert after.pipeline_hash is None
    assert after.result == {
        "status": "split_requested", "reason": "too big for one run",
    }
    assert after.start == "now"
    assert after.error is None
    events = queue.events(ticket.id)
    assert events[-1].kind == "split_requested"
    assert events[-1].data == {"reason": "too big for one run", "generation": 1}
    assert all(event.kind != "split" for event in events)


def test_worker_initial_state_carries_the_subdivide_handoff(tmp_path: Path) -> None:
    config = _config(tmp_path)
    state_dir = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state_dir)
    worker = Worker(
        config, state_dir, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    work = queue.add("work", repo=str(tmp_path / "repo"))
    work_state = worker._initial_state(work, work.generation)
    assert work_state["phase"] == "work"
    assert work_state["depth"] == 0
    assert work_state["split_reason"] is None

    parent = queue.add("parent", repo=str(tmp_path / "repo"))
    with queue.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET phase = 'subdivide', depth = 1, generation = 2, "
            "result_json = ? WHERE id = ?",
            (json.dumps({"status": "split_requested", "reason": "too big"}), parent.id),
        )
    queued = queue.get(parent.id)
    assert queued is not None
    state = worker._initial_state(queued, queued.generation)
    assert state["phase"] == "subdivide"
    assert state["depth"] == 1
    assert state["split_reason"] == "too big"
    assert state["generation"] == 2


def test_worker_initial_state_carries_the_real_depth_of_work_children(
    tmp_path: Path,
) -> None:
    """rev-final F1: the split-depth guard must see the queue's depth, not the default.

    A grandchild is a work-phase ticket; its lead needs depth 2 or a split plan
    skips the split_depth ask and burns a doomed splitter round instead.
    """
    config = _config(tmp_path)
    state_dir = tmp_path / "state"
    workspace = FakeWorkspace()
    queue = _queue(config, state_dir)
    worker = Worker(
        config, state_dir, harness=FakeHarness(), workspace=workspace, queue=queue,
    )
    root = queue.add("root", repo=str(tmp_path / "repo"))
    child = queue.add_subticket(root.id, "split:s0", "child", "first part")
    grandchild = queue.add_subticket(child, "split:s1", "grandchild", "second part")
    ticket = queue.get(grandchild)
    assert ticket is not None and ticket.depth == 2 and ticket.phase == "work"
    state = worker._initial_state(ticket, ticket.generation)
    assert state["depth"] == 2
    assert state["phase"] == "work"
    assert state.get("split_requested") is None
