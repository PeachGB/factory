from __future__ import annotations

import json
import multiprocessing as mp
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from factory_graph.config import load
from factory_graph.contracts import Output, Plan, Report, RoleResult, Status, Usage
from factory_graph.gitflow import GitWorkspace
from factory_graph.harness.fake import FakeHarness
from factory_graph.queue import TicketQueue
from factory_graph.worker import Worker

pytestmark = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not available")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=60,
    )


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Factory Test")
    _git(path, "config", "user.email", "factory-test@example.invalid")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "base.txt")
    _git(path, "commit", "-m", "initial")
    return path


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


def _config(tmp_path: Path, repo: Path, checks: list[str]) -> Any:
    path = tmp_path / "config.toml"
    path.write_text(
        f"""
[sandbox]
mode = "required"

[repos.{json.dumps(str(repo))}]
checks = {json.dumps(checks)}
""",
        encoding="utf-8",
    )
    return load(path, _env(tmp_path))


def _queue(config: Any, state: Path) -> TicketQueue:
    return TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
    )


def _report(request: Any, files_changed: list[str], follow_ups: list[dict[str, str]] | None = None) -> RoleResult:
    payload = {
        "summary": "built",
        "files_changed": files_changed,
        "checks_run": [],
        "risks": [],
        "follow_ups": follow_ups or [],
    }
    output = Report.model_validate(payload).model_dump(mode="json")
    return RoleResult(
        status=Status.OK,
        text="built",
        output=output,
        session_id=request.session_id,
        usage=Usage(),
        model=request.model.model,
    )


def _writer(name: str, content: str, follow_ups: list[dict[str, str]] | None = None):
    def build(request: Any) -> RoleResult:
        path = Path(request.cwd) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return _report(request, [name], follow_ups)
    return build


def _run(config: Any, state: Path, script: dict[tuple[str, int], Any]):
    fake = FakeHarness(script=script)
    worker = Worker(config, state, harness=fake)
    code = worker.run("once")
    return code, fake


def test_e2e_happy_path_integrates_and_leaves_checkout_untouched(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    config = _config(tmp_path, repo, ["test -f hello.txt"])
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("happy path", repo=str(repo))
    code, _fake = _run(
        config, state, {("build", 0): _writer("hello.txt", "hello\n")},
    )
    assert code == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result is not None
    assert after.result["status"] == "integrated"
    assert after.result["checks"]["passed"] is True
    sha = after.result["sha"]
    assert sha
    assert _git(repo, "show", f"dev:hello.txt").stdout == "hello\n"
    assert _git(repo, "rev-parse", "dev").stdout.strip() == sha
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert not (repo / "hello.txt").exists()
    assert (repo / "base.txt").read_text(encoding="utf-8") == "base\n"
    assert not (state / "worktrees" / ticket.id).exists()


def test_e2e_failing_check_then_fixed_in_second_build(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    config = _config(tmp_path, repo, ["grep -q good hello.txt"])
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("fix checks", repo=str(repo))
    code, fake = _run(
        config,
        state,
        {
            ("build", 0): _writer("hello.txt", "bad\n"),
            ("build", 1): _writer("hello.txt", "good\n"),
        },
    )
    assert code == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result is not None
    assert after.result["checks"]["passed"] is True
    assert _git(repo, "show", "dev:hello.txt").stdout == "good\n"
    builds = [request for request in fake.requests if request.role == "build"]
    assert len(builds) == 2
    assert "Checks failed" in builds[1].task or "grep -q good" in builds[1].task


def test_e2e_two_tickets_conflict_and_resolve(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    config = _config(tmp_path, repo, ["test -s base.txt"])
    state = tmp_path / "state"
    queue = _queue(config, state)

    first = queue.add("first", repo=str(repo))
    second = queue.add("second", repo=str(repo))
    GitWorkspace(state).prepare(second.id, "second", repo)
    code, _fake1 = _run(
        config, state, {("build", 0): _writer("base.txt", "one\n")},
    )
    assert code == 0
    assert queue.get(first.id).state == "done"
    assert _git(repo, "show", "dev:base.txt").stdout == "one\n"

    code, fake2 = _run(
        config,
        state,
        {
            ("build", 0): _writer("base.txt", "two\n"),
            ("build", 1): _writer("base.txt", "resolved\n"),
        },
    )
    assert code == 0
    after = queue.get(second.id)
    assert after is not None
    assert after.state == "done"
    assert _git(repo, "show", "dev:base.txt").stdout == "resolved\n"
    builds = [request for request in fake2.requests if request.role == "build"]
    assert len(builds) == 2
    assert "conflict" in builds[1].task.lower()
    assert (repo / "base.txt").read_text(encoding="utf-8") == "base\n"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def test_e2e_follow_up_ticket_is_queued(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    config = _config(tmp_path, repo, ["test -f hello.txt"])
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("with follow-up", repo=str(repo))
    follow_ups = [{"title": "Later work", "details": "Do this later"}]
    code, _fake = _run(
        config,
        state,
        {("build", 0): _writer("hello.txt", "hello\n", follow_ups=follow_ups)},
    )
    assert code == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result is not None
    records = after.result["follow_ups"]
    assert len(records) == 1
    assert records[0]["queued"] is True
    child_id = records[0]["ticket_id"]
    child = queue.get(child_id)
    assert child is not None
    assert child.parent_id == ticket.id
    assert child.priority == "low"
    assert child.state == "queued"
    assert child.title == "Later work"
    assert child.details == "Do this later"
    assert child.repo == str(repo)
    assert child.checks == ticket.checks


def test_e2e_custom_harness_from_pythonpath_runs_qa(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    module = tmp_path / "my_harness.py"
    module.write_text(
        """from __future__ import annotations

import json
from pathlib import Path

from factory_graph.contracts import (
    Access,
    Capabilities,
    OUTPUT_MODELS,
    Output,
    RoleResult,
    Status,
    Usage,
)


class MineHarness:
    name = "mine"

    def __init__(self, deps, provider, settings):
        self.deps = deps
        self.provider = provider
        self.settings = settings
        marker = settings.get("marker")
        if marker:
            Path(marker).write_text(
                json.dumps(
                    {
                        "provider": provider,
                        "settings": settings,
                        "secret_matches": deps.secret("MINE_API_KEY") == "custom-harness-secret",
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )

    def capabilities(self):
        return Capabilities(
            enforces_access=True,
            sandboxed=True,
            resume=True,
            usage=True,
            max_access=Access.WRITE,
        )

    def run(self, request):
        role = request.role
        if role == "lead":
            kind = Output.PLAN
            output = {
                "summary": "Use the custom harness",
                "acceptance_criteria": ["qa runs on the custom harness"],
                "roles": ["qa"],
                "build_task": "write qa.txt",
                "commit_message": "custom harness change",
                "question": None,
                "follow_ups": [],
            }
        elif role == "build":
            kind = Output.REPORT
            (Path(request.cwd) / "qa.txt").write_text("built\\n", encoding="utf-8")
            output = {
                "summary": "built",
                "files_changed": ["qa.txt"],
                "checks_run": [],
                "risks": [],
                "follow_ups": [],
            }
        elif role == "qa":
            kind = Output.VERDICT
            qa_marker = self.settings.get("qa_marker")
            if qa_marker:
                Path(qa_marker).write_text("qa ran\\n", encoding="utf-8")
            output = {
                "verdict": "accept",
                "summary": "qa passed on custom harness",
                "findings": [],
                "checks_run": ["custom qa"],
                "follow_ups": [],
            }
        else:
            kind = Output.VERDICT
            output = {
                "verdict": "accept",
                "summary": "accepted",
                "findings": [],
                "checks_run": [],
                "follow_ups": [],
            }
        validated = OUTPUT_MODELS[kind].model_validate(output).model_dump(mode="json")
        return RoleResult(
            status=Status.OK,
            text=output["summary"],
            output=validated,
            session_id=request.session_id,
            usage=Usage(),
            model=request.model.model,
        )


def create(provider, settings, deps):
    return MineHarness(deps, provider, settings)
""",
        encoding="utf-8",
    )
    marker = tmp_path / "marker.json"
    qa_marker = tmp_path / "qa.marker"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
[harnesses]
mine = "my_harness:create"

[providers.local]
harness = "mine"
marker = {json.dumps(str(marker))}
qa_marker = {json.dumps(str(qa_marker))}
expected_setting = "hello"
api_key_env = "MINE_API_KEY"

[roles.lead]
models = ["local/some-model"]

[roles.build]
models = ["local/some-model"]

[roles.qa]
models = ["local/some-model"]

[roles.review]
models = ["local/some-model"]

[repos.{json.dumps(str(repo))}]
checks = ["test -f qa.txt"]

[sandbox]
mode = "required"
""",
        encoding="utf-8",
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state-xdg"),
        "PYTHONPATH": str(tmp_path),
        "MINE_API_KEY": "custom-harness-secret",
    }
    binary = Path(sys.executable).with_name("factory-graph")
    state = str(tmp_path / "state")
    added = subprocess.run(
        [
            str(binary), "add", "Custom harness ticket",
            "--repo", str(repo), "--config", str(config_path), "--state-dir", state,
        ],
        capture_output=True, text=True, env=env, timeout=90,
    )
    assert added.returncode == 0, added.stderr
    ticket_id = added.stdout.strip()
    ran = subprocess.run(
        [
            str(binary), "run", "--once",
            "--config", str(config_path), "--state-dir", state,
        ],
        capture_output=True, text=True, env=env, timeout=180,
    )
    assert ran.returncode == 0, ran.stderr + ran.stdout
    assert "Traceback" not in ran.stderr
    status = subprocess.run(
        [
            str(binary), "status", ticket_id, "--json",
            "--config", str(config_path), "--state-dir", state,
        ],
        capture_output=True, text=True, env=env, timeout=90,
    )
    assert status.returncode == 0
    payload = json.loads(status.stdout)
    assert payload["state"] == "done"
    assert payload["result"]["checks"]["passed"] is True
    assert qa_marker.read_text(encoding="utf-8") == "qa ran\n"
    recorded = json.loads(marker.read_text(encoding="utf-8"))
    assert recorded["provider"] == "local"
    assert recorded["secret_matches"] is True
    assert recorded["settings"] == {
        "harness": "mine",
        "marker": str(marker),
        "qa_marker": str(qa_marker),
        "expected_setting": "hello",
        "api_key_env": "MINE_API_KEY",
    }
    assert _git(repo, "show", "dev:qa.txt").stdout == "built\n"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert not (repo / "qa.txt").exists()


def _question_plan(request: Any) -> RoleResult:
    payload = {
        "summary": "plan",
        "acceptance_criteria": ["acceptance"],
        "roles": [],
        "build_task": "build",
        "commit_message": "commit",
        "question": "Continue?",
        "follow_ups": [],
    }
    output = Plan.model_validate(payload).model_dump(mode="json")
    return RoleResult(
        status=Status.OK,
        text="plan",
        output=output,
        session_id=request.session_id,
        usage=Usage(),
        model=request.model.model,
    )


def _kill_after_new_generation_target(config_path: str, state_dir: str) -> None:
    from factory_graph.config import load as load_config
    from factory_graph.queue import Claim

    original = Claim.new_generation

    def crash(self):
        original(self)
        os.kill(os.getpid(), signal.SIGKILL)

    Claim.new_generation = crash
    config = load_config(config_path, os.environ)
    Worker(
        config, Path(state_dir), harness=FakeHarness(),
    ).run("once")


def test_new_generation_crash_recovers_by_aborting_pending_merge(
    tmp_path: Path,
) -> None:
    import sqlite3

    repo = _make_repo(tmp_path / "repo")
    config = _config(tmp_path, repo, [])
    state = tmp_path / "state"
    queue = _queue(config, state)
    ticket = queue.add("crash window", repo=str(repo))
    first_fake = FakeHarness(script={("lead", 0): _question_plan})
    first_worker = Worker(config, state, harness=first_fake)
    assert first_worker.run("once") == 0
    queue.answer(ticket.id, "abandon")
    second_worker = Worker(config, state, harness=FakeHarness())
    assert second_worker.run("once") == 0
    failed = queue.get(ticket.id)
    assert failed is not None
    assert failed.state == "failed"

    workspace = GitWorkspace(state, config.git.integration_branch)
    ws = workspace.prepare(ticket.id, ticket.title, repo)
    worktree = Path(ws.path)
    (worktree / "base.txt").write_text("ticket\n", encoding="utf-8")
    workspace.commit(ws, "ticket base", workspace.snapshot(ws))

    dev_ws = workspace.prepare("t-devcrashtest", "dev branch", repo)
    dev_tree_path = Path(dev_ws.path)
    (dev_tree_path / "base.txt").write_text("dev\n", encoding="utf-8")
    workspace.commit(dev_ws, "dev base", workspace.snapshot(dev_ws))
    integrated = workspace.integrate(dev_ws)
    assert integrated.status == "integrated"
    workspace.cleanup(dev_ws, integrated.sha)

    merge = workspace.merge_integration(ws)
    assert merge.status == "conflict"
    assert "<<<<<<<" in (worktree / "base.txt").read_text(encoding="utf-8")
    queue.retry(ticket.id)

    ctx = mp.get_context("spawn")
    killer = ctx.Process(
        target=_kill_after_new_generation_target,
        args=(str(tmp_path / "config.toml"), str(state)),
    )
    killer.start()
    killer.join(60)
    if killer.is_alive():
        killer.kill()
        killer.join(5)
    assert killer.exitcode == -signal.SIGKILL
    after_crash = queue.get(ticket.id)
    assert after_crash is not None
    assert after_crash.generation == 1
    assert after_crash.retry_requested is False
    assert after_crash.state == "running"
    assert "<<<<<<<" in (worktree / "base.txt").read_text(encoding="utf-8")
    # The pending merge was still present after the crash.
    markers = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True, text=True, timeout=30,
    )
    assert markers.returncode == 0

    resumed_fake = FakeHarness(script={("lead", 0): _question_plan})
    resumed = Worker(config, state, harness=resumed_fake)
    assert resumed.run("once") == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "needs_you"
    assert after.generation == 1
    assert after.question is not None
    assert after.question["question"] == "Continue?"
    assert any(request.role == "lead" for request in resumed_fake.requests)
    assert (worktree / "base.txt").read_text(encoding="utf-8") == "ticket\n"
    markers_after = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True, text=True, timeout=30,
    )
    assert markers_after.returncode != 0
    status = subprocess.run(
        ["git", "-C", str(worktree), "status", "--porcelain"],
        capture_output=True, text=True, timeout=30,
    )
    assert status.returncode == 0
    assert status.stdout.strip() == ""
