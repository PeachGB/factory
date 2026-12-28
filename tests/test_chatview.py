from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from factory_graph import chatview, config as config_module, jobs, proposals
from factory_graph.api import h_tickets
from factory_graph.branchdesk import BranchDesk
from factory_graph.chat import ChatStore
from factory_graph.contracts import (
    Access,
    CommandResult,
    DiffResult,
    HarnessDeps,
    ModelRef,
    Output,
    RoleRequest,
    WorkspaceError,
)
from factory_graph.docstore import DocStore
from factory_graph.external import ExternalStore
from factory_graph.harness.tools import MAX_PAGE_CHARS, MAX_RESULT_CHARS, create_toolbox
from factory_graph.integration import Integration
from factory_graph.projects import ProjectStore
from factory_graph.queue import TicketQueue


class IntegrationStub:
    def git(self, project: Any) -> SimpleNamespace:
        return SimpleNamespace(tips=lambda: None)


class FakeKeys:
    def __init__(self, present: set[str]) -> None:
        self.values = set(present)
        self.calls: list[str] = []

    def present(self, name: str) -> str | None:
        self.calls.append(name)
        return "keyring" if name in self.values else None

    def get(self, name: str) -> str | None:
        raise AssertionError("chatview must never read a key value")


def _patch_keys(monkeypatch: pytest.MonkeyPatch, keys: FakeKeys) -> None:
    class FakeKeyRing:
        @classmethod
        def default_stores(cls, config_dir: Any) -> FakeKeys:
            return keys

    monkeypatch.setattr(chatview, "KeyRing", FakeKeyRing)


def _setup(tmp_path: Path):
    for name in ("home", "config", "state"):
        (tmp_path / name).mkdir(exist_ok=True)
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "LANG": "C.UTF-8",
    }
    cfg = config_module.load(None, env)
    config_dir = tmp_path / "config" / "factory-graph"
    docs = DocStore(config_dir, lambda: cfg)
    queue = TicketQueue(tmp_path / "state")
    projects = ProjectStore(docs)
    return cfg, config_dir, docs, queue, projects


class FakeProjects:
    def __init__(self, project: Any) -> None:
        self.project = project

    def get(self, project_id: str) -> SimpleNamespace:
        if project_id != self.project.id:
            from factory_graph.docstore import NotFound
            raise NotFound("project", project_id)
        return SimpleNamespace(doc=self.project)


def _project(**updates: Any) -> SimpleNamespace:
    values = {
        "id": "web",
        "name": "Web",
        "repo": "/home/someone/secret-repo-folder/web",
        "mode": "manual",
        "target_branch": "main",
        "integration_branch": "factory/integration",
        "checks": ["pytest -q"],
        "network": False,
        "try_command": None,
        "try_network": False,
        "extra_ro_paths": ["/srv/user-written"],
        "pipeline": "default",
        "research_pipeline": "research",
        "devops_pipeline": "devops",
    }
    values.update(updates)
    return SimpleNamespace(**values)


def _context(
    project: Any, queue: TicketQueue, docs: DocStore, cfg: Any, *,
    projects: Any = None, branches: Any = None,
) -> proposals.Context:
    if branches is None:
        branches = SimpleNamespace(integration=IntegrationStub(), active=lambda _project: [])
    return proposals.Context(
        queue=queue, projects=projects if projects is not None else FakeProjects(project),
        branches=branches, docs=docs, config=cfg, project_id=project.id, thread_id="c-1",
    )


class FakeEmptyMergeDesk:
    def __init__(self, queue_arg: Any, integration: Any) -> None:
        self.queue = queue_arg

    def status(self, project_doc: Any) -> dict[str, Any]:
        return {"ahead": 0, "behind": 0, "tickets": [], "current": None}


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "U",
        "GIT_AUTHOR_EMAIL": "u@example.invalid",
        "GIT_COMMITTER_NAME": "U",
        "GIT_COMMITTER_EMAIL": "u@example.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True,
    ).stdout


def test_summary_has_the_short_state_without_secrets_addresses_requests_or_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _config_dir, docs, queue, projects = _setup(tmp_path)
    repo_dir = tmp_path / "secret-repo-folder"
    checkout_dir = tmp_path / "secret-user-checkout"
    project = _project(repo=str(repo_dir))
    queue.pause("web", "factory paused it")
    ExternalStore(queue).create(
        kind="ticket", project_id="web", title="SECRET REQUEST TITLE",
        body={"template": "free", "fields": {"description": "SECRET REQUEST BODY"}},
        client="outside-chat",
    )

    class FakeBranches:
        integration = IntegrationStub()

        def active(self, project_doc: Any) -> list[dict[str, Any]]:
            return [{
                "ticket_id": "t-00000001", "state": "ready", "ticket_state": "done",
                "target_branch": "main", "target_sha": "a" * 40, "merge_sha": "b" * 40,
                "sources": [{"name": "feature", "sha": "c" * 40, "state": "current",
                             "now": "same", "inside": None}],
                "blocked": {
                    "reason": "dirty", "path": str(checkout_dir),
                    "command": f"git -C {checkout_dir} merge --ff-only {'b' * 40}",
                },
                "checked": True,
            }]

    class FakeMergeDesk:
        def __init__(self, queue_arg: Any, integration: Any) -> None:
            self.queue = queue_arg

        def status(self, project_doc: Any) -> dict[str, Any]:
            return {
                "ahead": 3, "behind": 1,
                "tickets": [{"id": "t-00000002", "title": "Ready work"}],
                "current": {
                    "ticket_id": "m-00000001", "state": "ready",
                    "target_branch": "main", "target_sha": "d" * 40,
                    "integration_sha": "e" * 40, "merge_sha": "f" * 40,
                    "blocked": {
                        "reason": "in_progress", "path": str(checkout_dir),
                        "command": f"git -C {checkout_dir} merge --ff-only {'f' * 40}",
                    },
                },
            }

    monkeypatch.setattr(chatview, "MergeDesk", FakeMergeDesk)
    keys = FakeKeys({"ANTHROPIC_API_KEY"})
    _patch_keys(monkeypatch, keys)
    context = _context(
        project, queue, docs, cfg, projects=projects, branches=FakeBranches(),
    )
    summary = chatview.summary(context, project)
    text = json.dumps(summary, ensure_ascii=False, default=str)

    assert summary["paused"] is True and summary["pause_reason"] == "factory paused it"
    assert summary["project"]["name"] == "Web"
    assert summary["project"]["extra_ro_paths"] == ["/srv/user-written"]
    assert summary["project"]["pipeline"] == "default"
    assert summary["merge"]["ahead"] == 3 and summary["merge"]["behind"] == 1
    assert summary["merge"]["tickets"] == [{"id": "t-00000002", "title": "Ready work"}]
    assert summary["merge"]["current"]["state"] == "ready"
    assert summary["merge"]["current"]["blocked"] == {"reason": "in_progress"}
    assert summary["branch_merges"][0]["blocked"] == {"reason": "dirty"}
    assert summary["branch_merges"][0]["sources"][0]["name"] == "feature"
    assert summary["outside_requests"] == 1
    assert summary["agents"] and {"id", "name", "role", "models", "effort", "access", "skills"} <= set(
        summary["agents"][0]
    )
    assert "prompt" not in summary["agents"][0] and "description" not in summary["agents"][0]
    default = next(item for item in summary["pipelines"] if item["id"] == "default")
    assert default["kind"] == "work" and "Builder" in default["steps"]
    providers = {item["name"]: item["key"] for item in summary["providers"]}
    assert providers["anthropic"] == "present"
    assert providers["opencode-go"] == "missing"
    assert providers["claude-code"] == "not_needed"
    assert summary["limits"] == {
        "max_parallel": cfg.service.max_parallel,
        "build_rounds": cfg.limits.build_rounds,
        "conflict_rounds": cfg.limits.conflict_rounds,
        "event_days": cfg.service.event_days,
    }
    for forbidden in (
        str(repo_dir), str(checkout_dir), "/home/someone/secret-repo-folder/web",
        "SECRET REQUEST TITLE", "SECRET REQUEST BODY", "outside-chat",
        "https://secret-provider.invalid", cfg.providers["opencode-go"].base_url,
        "ANTHROPIC_API_KEY", "OPENCODE_API_KEY",
    ):
        assert forbidden not in text
    assert "repo" not in summary["project"]


def test_summary_unknown_git_state_and_other_failures_go_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    project = _project()
    keys = FakeKeys(set())
    _patch_keys(monkeypatch, keys)

    class BrokenBranches:
        integration = IntegrationStub()

        def active(self, project_doc: Any) -> list[dict[str, Any]]:
            raise WorkspaceError(f"git -C {tmp_path}/secret failed")

    class BrokenMergeDesk:
        def __init__(self, queue_arg: Any, integration: Any) -> None:
            pass

        def status(self, project_doc: Any) -> dict[str, Any]:
            raise WorkspaceError(f"git -C {tmp_path}/secret failed")

    monkeypatch.setattr(chatview, "MergeDesk", BrokenMergeDesk)
    context = _context(project, queue, docs, cfg, branches=BrokenBranches())
    summary = chatview.summary(context, project)
    assert summary["merge"] is None
    assert summary["branch_merges"] is None
    assert str(tmp_path) not in json.dumps(summary, ensure_ascii=False, default=str)

    class BrokenQueue:
        def project_state(self, project_id: str) -> Any:
            raise RuntimeError("queue failed")

    broken_queue_ctx = proposals.Context(
        queue=BrokenQueue(), projects=FakeProjects(project), branches=context.branches,
        docs=docs, config=cfg, project_id=project.id, thread_id="c-1",
    )
    with pytest.raises(RuntimeError, match="queue failed"):
        chatview.summary(broken_queue_ctx, project)

    class BrokenDocs:
        config_dir = docs.config_dir

        def effective_agents(self) -> dict[str, Any]:
            raise RuntimeError("docs failed")

    broken_docs_ctx = proposals.Context(
        queue=queue, projects=FakeProjects(project), branches=context.branches,
        docs=BrokenDocs(), config=cfg, project_id=project.id, thread_id="c-1",
    )
    with pytest.raises(RuntimeError, match="docs failed"):
        chatview.summary(broken_docs_ctx, project)


def test_a_pipeline_file_that_cannot_be_read_does_not_stop_the_summary(tmp_path: Path) -> None:
    cfg, config_dir, docs, queue, _projects = _setup(tmp_path)
    (config_dir / "pipelines").mkdir(parents=True, exist_ok=True)
    (config_dir / "pipelines" / "broken.json").write_text("{", encoding="utf-8")
    pipelines = {row["id"]: row for row in chatview._pipelines(_context(_project(), queue, docs, cfg).docs)}
    assert pipelines["broken"]["steps"] is None
    assert pipelines["default"]["steps"]


def test_app_read_branches_strips_the_checkout_path(tmp_path: Path) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    project = _project()
    checkout = str(tmp_path / "secret-checkout")
    seen: list[Any] = []

    class FakeBranches:
        integration = object()

        def branches(self, project_doc: Any, target: str | None = None) -> dict[str, Any]:
            seen.append((project_doc.id, target))
            return {
                "target": {"name": "main", "sha": "a" * 40},
                "branches": [{
                    "name": "main", "sha": "a" * 40, "date": "2026-12-28T00:00:00+00:00",
                    "subject": "Commit title", "ahead": 0, "behind": 0,
                    "checked_out": checkout, "dirty": True,
                    "source_reason": "destination", "target_reason": None,
                }],
                "truncated": False,
            }

    context = _context(project, queue, docs, cfg, branches=FakeBranches())
    text = chatview.app_read(context, {"what": "branches", "id": "main"})
    data = json.loads(text)
    assert seen == [("web", "main")]
    assert data["target"] == {"name": "main", "sha": "a" * 40}
    row = data["branches"][0]
    assert row["name"] == "main" and row["subject"] == "Commit title"
    assert row["dirty"] is True and row["source_reason"] == "destination"
    assert "checked_out" not in row and checkout not in text


def test_app_read_pipeline_agent_skill_ticket_and_diff(tmp_path: Path) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    project = _project()
    docs.skills.save("note", "---\nname: Note\ndescription: A test skill\n---\nSkill body\n")

    ticket = queue.add("Quedó raro", details="Detalle completo", project_id="web")
    foreign = queue.add("Otro", project_id="api")
    run_count = [0]

    def run(prompt: str, node: str, role: str, output: Any) -> None:
        run_count[0] += 1
        with queue.transaction() as conn:
            conn.execute(
                "INSERT INTO runs(ticket_id, generation, key, node, agent, role, round, state, "
                "started_at, output_json) VALUES (?, 0, ?, ?, ?, ?, 0, 'ok', '2026-12-28T00:00:00+00:00', ?)",
                (ticket.id, f"k-{run_count[0]}", node, node, role, json.dumps(output)),
            )

    run("lead", "plan", "lead", {"summary": "Plan", "acceptance_criteria": ["a"]})
    run("build", "build", "build", {"summary": "Built", "files_changed": ["a.py"]})
    run("build again", "build", "build", {"summary": "Rebuilt", "files_changed": ["b.py"]})
    queue.add_change(ticket.id, "cambiá el texto")
    with queue.claim(ticket.id) as claim:
        claim.needs_you({
            "interrupt_id": "i-1", "kind": "question", "question": "¿Cuál?",
            "context": {"node": "ask"},
        })

    class FakeIntegration:
        calls: list[Any] = []

        def ticket_diff(self, ticket_obj: Any, branch: str, *, path: str | None,
                        max_chars: int) -> tuple[DiffResult, bool]:
            self.calls.append((ticket_obj.id, branch, path, max_chars))
            return DiffResult(files=("a.py",), text="diff --git a/a.py b/a.py\n+x"), True

    integration = FakeIntegration()
    context = _context(
        project, queue, docs, cfg,
        branches=SimpleNamespace(integration=integration),
    )

    pipeline = json.loads(chatview.app_read(context, {"what": "pipeline", "id": "default"}))
    assert pipeline["id"] == "default" and "nodes" in pipeline
    agent = json.loads(chatview.app_read(context, {"what": "agent", "id": "chat"}))
    assert agent["id"] == "chat" and agent["name"] == "Chat" and agent["instructions"]
    skill = json.loads(chatview.app_read(context, {"what": "skill", "id": "note"}))
    assert skill["id"] == "note" and "Skill body" in skill["text"]
    got = json.loads(chatview.app_read(context, {"what": "ticket", "id": ticket.id}))
    assert got["id"] == ticket.id and got["details"] == "Detalle completo"
    assert got["plan"] == {"summary": "Plan", "acceptance_criteria": ["a"]}
    assert {stage["node"]: stage["output"]["summary"] for stage in got["stages"]} == {
        "plan": "Plan", "build": "Rebuilt",
    }
    assert got["question"]["question"] == "¿Cuál?" and got["question"]["interrupt_id"] == "i-1"
    assert [change["text"] for change in got["changes"]] == ["cambiá el texto"]
    with pytest.raises(chatview.ReadError) as missing:
        chatview.app_read(context, {"what": "ticket", "id": foreign.id})
    assert "not found" in str(missing.value)

    diff = json.loads(chatview.app_read(context, {"what": "diff", "id": ticket.id}))
    assert diff == {
        "files": ["a.py"], "text": "diff --git a/a.py b/a.py\n+x",
        "total": len("diff --git a/a.py b/a.py\n+x"), "truncated": False, "live": True,
    }
    assert integration.calls == [
        (ticket.id, "factory/integration", None, h_tickets.MAX_LIVE_DIFF),
    ]
    with pytest.raises(chatview.ReadError):
        chatview.app_read(context, {"what": "diff", "id": foreign.id})


def test_app_read_diff_uses_the_merge_destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    project = _project()
    ticket = queue.add("Merge", project_id="web", kind="merge")
    monkeypatch.setattr(queue, "get_merge", lambda _id: SimpleNamespace(target_branch="main"))
    monkeypatch.setattr(queue, "get_branch_merge", lambda _id: None)
    seen: list[str] = []

    class FakeIntegration:
        def ticket_diff(self, ticket_obj: Any, branch: str, *, path: str | None,
                        max_chars: int):
            seen.append(branch)
            return DiffResult(files=(), text=""), False

    context = _context(
        project, queue, docs, cfg,
        branches=SimpleNamespace(integration=FakeIntegration()),
    )
    text = chatview.app_read(context, {"what": "diff", "id": ticket.id})
    assert seen == ["main"] and json.loads(text)["files"] == []


def test_app_read_repository_that_disappeared_gives_short_fixed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    _patch_keys(monkeypatch, FakeKeys(set()))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "init")
    project = _project(repo=str(repo))
    context = proposals.Context(
        queue=queue, projects=FakeProjects(project),
        branches=BranchDesk(queue, Integration(tmp_path / "state")),
        docs=docs, config=cfg, project_id=project.id, thread_id="c-1",
    )
    listed = json.loads(chatview.app_read(context, {"what": "branches"}))
    assert "main" in [row["name"] for row in listed["branches"]]

    shutil.rmtree(repo)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    deps = HarnessDeps(
        state_dir=tmp_path / "tool-state",
        secret=lambda name: None,
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=SimpleNamespace(run=lambda *args: CommandResult(exit_code=0, output="")),
        app_read=lambda arguments: chatview.app_read(context, arguments),
    )
    request = RoleRequest(
        ticket_id="t-00000001", role="chat", instructions="i", task="t", cwd=worktree,
        access=Access.READ, output=Output.REPLY, session_id="s", model=ModelRef("p", "m"),
    )
    outcome = create_toolbox(request, deps).call("app_read", {"what": "branches"})
    assert outcome.is_error is True
    assert outcome.text == "error: ReadError: could not read branches now"
    assert str(tmp_path) not in outcome.text and "git" not in outcome.text
    summary = chatview.summary(context, project)
    assert summary["merge"] is None
    assert str(tmp_path) not in json.dumps(summary, ensure_ascii=False, default=str)


def test_app_read_unexpected_docs_failure_gives_short_fixed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    context = _context(_project(), queue, docs, cfg)

    def broken(_pipeline_id: str) -> Any:
        raise OSError(f"cannot read {tmp_path}/secret/file")

    monkeypatch.setattr(docs, "get_pipeline", broken)
    with pytest.raises(chatview.ReadError) as caught:
        chatview.app_read(context, {"what": "pipeline", "id": "default"})
    assert str(caught.value) == "could not read pipeline now"


def test_app_read_branches_500_in_tool_pages(tmp_path: Path) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    project = _project()
    rows = [{
        "name": f"branch-{index:04d}", "sha": f"{index:040x}",
        "date": "2026-12-28T00:00:00+00:00", "subject": f"Commit title {index}",
        "ahead": index, "behind": 0, "dirty": False,
        "source_reason": None, "target_reason": None,
    } for index in range(500)]

    class FakeBranches:
        integration = object()

        def branches(self, project_doc: Any, target: str | None = None) -> dict[str, Any]:
            return {"target": {"name": "main", "sha": "0" * 40}, "branches": rows, "truncated": False}

    context = _context(project, queue, docs, cfg, branches=FakeBranches())
    expected = chatview.app_read(context, {"what": "branches"})
    assert "branch-0000" in expected and "branch-0499" in expected

    worktree = tmp_path / "wt"
    worktree.mkdir()
    deps = HarnessDeps(
        state_dir=tmp_path / "tool-state",
        secret=lambda name: None,
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=SimpleNamespace(run=lambda *args: CommandResult(exit_code=0, output="")),
        app_read=lambda arguments: chatview.app_read(context, arguments),
    )
    request = RoleRequest(
        ticket_id="t-00000001", role="chat", instructions="i", task="t", cwd=worktree,
        access=Access.READ, output=Output.REPLY, session_id="s", model=ModelRef("p", "m"),
    )
    box = create_toolbox(request, deps)
    offset = 0
    pages = []
    for _ in range(20):
        outcome = box.call("app_read", {"what": "branches", "offset": offset})
        assert outcome.is_error is False
        assert len(outcome.text) <= MAX_RESULT_CHARS
        assert "[... truncated ...]" not in outcome.text
        header, sep, chunk = outcome.text.partition("\n")
        assert sep and len(chunk) <= MAX_PAGE_CHARS
        pages.append(chunk)
        match = re.search(r"more: call again with offset=(\d+)", header)
        if match is None:
            break
        next_offset = int(match.group(1))
        assert next_offset > offset
        offset = next_offset
    else:
        raise AssertionError("app_read branches paging did not finish")
    assert len(pages) >= 2
    assert "".join(pages) == expected


def test_app_read_rejects_unknown_or_missing_ids_without_paths(tmp_path: Path) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    context = _context(_project(), queue, docs, cfg)
    with pytest.raises(chatview.ReadError, match="unknown what"):
        chatview.app_read(context, {"what": "keys"})
    for what in ("pipeline", "agent", "skill", "ticket", "diff"):
        with pytest.raises(chatview.ReadError, match="id is required"):
            chatview.app_read(context, {"what": what})
    with pytest.raises(chatview.ReadError, match="not found"):
        chatview.app_read(context, {"what": "agent", "id": "nope"})
    with pytest.raises(chatview.ReadError, match="not found"):
        chatview.app_read(context, {"what": "ticket", "id": "t-missing"})


def test_said_omits_state_for_open_and_ticket_for_chat_set_model() -> None:
    said = jobs._said({
        "author": "factory", "text": "Listo", "proposals": [
            {
                "kind": "chat.set_model", "state": "confirmed", "params": {"model": "p/m"},
                "result": {"id": "c-thread123", "title": "Hola", "model": "p/m"},
            },
            {"kind": "open", "state": "pending", "params": {"screen": "ticket", "id": "t-1"},
             "result": None},
            {"kind": "ticket.create", "state": "confirmed", "params": {},
             "result": {"id": "t-00000001"}},
            {"kind": "ticket.change", "state": "confirmed", "params": {"id": "t-00000001"},
             "result": {"ticket_id": "t-00000002"}},
            {"kind": "project.update", "state": "confirmed",
             "params": {"changes": {}}, "result": {"doc": {"id": "web"}, "hash": "h"}},
            {"kind": "branch_merge.create", "state": "confirmed", "params": {},
             "result": {"ticket_id": "t-00000003"}},
        ],
    })
    assert said["proposals"] == [
        {"kind": "chat.set_model", "state": "confirmed"},
        {"kind": "open"},
        {"kind": "ticket.create", "state": "confirmed", "ticket": "t-00000001"},
        {"kind": "ticket.change", "state": "confirmed", "ticket": "t-00000002"},
        {"kind": "project.update", "state": "confirmed"},
        {"kind": "branch_merge.create", "state": "confirmed", "ticket": "t-00000003"},
    ]


def test_chat_task_includes_the_app_summary_and_keeps_data_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _config_dir, docs, queue, projects = _setup(tmp_path)
    store = ChatStore(queue)
    thread = store.create_thread("web")["id"]
    _message_id, job_id = store.send(thread, "Hola")
    project = _project()
    monkeypatch.setattr(chatview, "MergeDesk", FakeEmptyMergeDesk)
    _patch_keys(monkeypatch, FakeKeys(set()))
    context = _context(project, queue, docs, cfg, projects=projects)

    text = jobs.chat_task(store, queue, store.job(job_id), project, context=context)
    assert "## Project" in text and "## App state" in text and "## Open tickets" in text
    assert "paused" in text and "outside_requests" in text


def test_only_a_chat_job_gets_the_app_read_reader(tmp_path: Path) -> None:
    cfg, _config_dir, docs, queue, _projects = _setup(tmp_path)
    context = _context(_project(), queue, docs, cfg)
    assert jobs.app_read_for(context, "preflight") is None
    reader = jobs.app_read_for(context, "chat")
    assert callable(reader)
    with pytest.raises(chatview.ReadError, match="unknown what"):
        reader({"what": "keys"})


def test_dropped_note_adds_the_reason_and_uses_the_language() -> None:
    es = jobs._dropped_note(1, "es", ["la rama `x` no existe"])
    en = jobs._dropped_note(2, "en", ["la rama `x` no existe", "la rama `x` no existe"])
    assert es == "(Descarté una propuesta que no se podía aplicar: la rama `x` no existe.)"
    assert en == "(Dropped 2 proposals that could not be applied: la rama `x` no existe.)"
    assert jobs._dropped_note(1, "es") == "(Descarté una propuesta que no se podía aplicar.)"
