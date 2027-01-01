"""Real-socket API tests for the handlers of sections 3.4, 3.8, 3.9 and 3.11.

Each test drives the real handler modules through RpcServer/RpcClient over a Unix socket, with a real
TicketQueue, Core, git repositories and a small temporary state/config setup.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import subprocess
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from factory_graph import config as config_module
from factory_graph.api.client import RpcClient
from factory_graph.api.server import RpcError, RpcServer
from factory_graph.core import Core
from factory_graph.gitflow import GitWorkspace
from factory_graph.integration import ProjectGit
from factory_graph.keys import EnvFileStore, KeyRing, KeyStoreError
from factory_graph.mergeflow import MergeDesk, MergeWorkspace
from factory_graph.proc import ProcResult
from factory_graph.queue import TicketQueue
from factory_graph.service import QueueEventSource


def _git(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None):
    full = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "U",
        "GIT_AUTHOR_EMAIL": "u@example.invalid",
        "GIT_COMMITTER_NAME": "U",
        "GIT_COMMITTER_EMAIL": "u@example.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if env:
        full.update(env)
    res = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=full,
    )
    if check and res.returncode:
        raise AssertionError((args, res.stdout, res.stderr))
    return res


def _commit(repo: Path, name: str, text: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"Edit {name}")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _new_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _commit(path, "README.md", "base\n")
    return path


class MemoryStore:
    """A deterministic key store for the canary test: nothing is written to disk."""

    name = "memory"

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def available(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        self.values[key] = value

    def clear(self, key: str) -> None:
        self.values.pop(key, None)


class Api:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch, config_toml: str | None = None) -> None:
        self.base = base
        base.mkdir(parents=True, exist_ok=True)
        self.home = base / "home"
        self.config_root = base / "config"
        self.runtime = base / "runtime"
        self.state_xdg = base / "state-xdg"
        for path in (self.home, self.config_root, self.runtime, self.state_xdg):
            path.mkdir(parents=True, exist_ok=True)
        self.runtime.chmod(0o700)
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config_root),
            "XDG_STATE_HOME": str(self.state_xdg),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
        }
        for key, value in self.env.items():
            monkeypatch.setenv(key, value)
        for key in list(os.environ):
            if key.startswith("GIT_"):
                monkeypatch.delenv(key, raising=False)

        self.state = base / "state"
        self.config_dir = self.config_root / "factory-graph"
        if config_toml is not None:
            self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.config_dir / "config.toml").write_text(config_toml, encoding="utf-8")

        self.queue = TicketQueue(self.state)
        self.kicks = 0
        self.interrupted: list[str] = []
        self.cancelled_jobs: list[str] = []
        scheduler = types.SimpleNamespace(
            kick=self._kick,
            running=lambda: [],
            job_count=lambda: 0,
            interrupt=lambda ticket_id: self.interrupted.append(ticket_id) or False,
            cancel_job=lambda job_id: self.cancelled_jobs.append(job_id) or False,
        )
        self.config = config_module.load(None, self.env)
        self.core = Core(
            self.queue, self.config, config_path=None, state_dir=self.state,
            scheduler=scheduler, env=self.env,
        )
        # Use the real 0600 env-file fallback so tests never touch a session keyring.
        self.core.keys = KeyRing([EnvFileStore(self.core.config_dir / "env")])
        self.socket_path = self.runtime / "api.sock"
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._server: RpcServer | None = None
        self._source: QueueEventSource | None = None
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._client: RpcClient | None = None
        self._land_count = 0

    def _kick(self) -> None:
        self.kicks += 1

    def start(self) -> "Api":
        def run() -> None:
            async def main() -> None:
                try:
                    self._loop = asyncio.get_running_loop()
                    self._stop = asyncio.Event()
                    self._source = QueueEventSource(self.queue)
                    self._source.attach(self._loop)
                    self._server = RpcServer(self.socket_path, source=self._source, context=self.core)
                    await self._server.start()
                    self._ready.set()
                    assert self._stop is not None
                    await self._stop.wait()
                    await self._server.close()
                    await self._source.close()
                except BaseException as exc:  # pragma: no cover - surfaced in start()
                    self._error = exc
                    self._ready.set()

            asyncio.run(main())

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert self._ready.wait(10), "API server did not start in time"
        if self._error is not None:
            raise self._error
        self._client = RpcClient(self.socket_path, timeout=20).connect()
        return self

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._loop is not None and self._stop is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(10)
            assert not self._thread.is_alive(), "API server thread did not stop"

    def call(self, method: str, **params: Any) -> Any:
        assert self._client is not None
        return self._client.call(method, params)

    def error(self, method: str, **params: Any) -> tuple[str, dict[str, Any]]:
        with pytest.raises(RpcError) as caught:
            self.call(method, **params)
        return caught.value.kind, caught.value.data

    def add(self, repo: Path, **changes: Any) -> dict[str, Any]:
        doc = {**self.call("project.probe", path=str(repo))["suggested"], **changes}
        doc.pop("id")
        return self.call("project.add", doc=doc)

    def land(self, repo: Path, edit) -> str:
        self._land_count += 1
        wt = self.base / f"landwt-{self._land_count}"
        _git(repo, "worktree", "add", "-q", "--detach", str(wt), "factory/integration")
        edit(wt)
        _git(wt, "add", "-A")
        _git(wt, "commit", "-qm", "ticket work")
        sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "worktree", "remove", "--force", str(wt))
        _git(repo, "update-ref", "refs/heads/factory/integration", sha)
        return sha

    def ready(self, repo: Path, **changes: Any) -> tuple[str, dict[str, Any]]:
        pid = self.add(repo, **changes)["doc"]["id"]
        self.land(repo, lambda w: (w / "new.txt").write_text("x\n", encoding="utf-8"))
        merge = self.call("merge.prepare", project_id=pid)
        assert merge["state"] == "ready"
        return pid, merge

    def diverge(self, repo: Path, **changes: Any) -> tuple[str, dict[str, Any]]:
        pid = self.add(repo, **changes)["doc"]["id"]
        _commit(repo, "user.txt", "user commit\n")
        self.land(repo, lambda w: (w / "work.txt").write_text("ticket\n", encoding="utf-8"))
        merge = self.call("merge.prepare", project_id=pid)
        assert merge["state"] == "preparing"
        return pid, merge


@pytest.fixture
def api_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    instances: list[Api] = []

    def make(*, config_toml: str | None = None) -> Api:
        instance = Api(tmp_path / f"srv{len(instances)}", monkeypatch, config_toml).start()
        instances.append(instance)
        return instance

    try:
        yield make
    finally:
        for instance in reversed(instances):
            instance.close()


@pytest.fixture
def api(api_factory):
    return api_factory()


# --- merge handlers (sections 3.11 and 6.5) ---------------------------------------

def test_merge_status_prepare_ready_and_apply_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]

    empty = api.call("merge.status", project_id=pid)
    assert empty == {"ahead": 0, "behind": 0, "tickets": [], "current": None}
    kind, data = api.error("merge.prepare", project_id=pid)
    assert kind == "MERGE" and data["reason"] == "nothing"

    api.land(repo, lambda w: (w / "new.txt").write_text("x\n", encoding="utf-8"))
    ahead = api.call("merge.status", project_id=pid)
    assert ahead["ahead"] == 1 and ahead["behind"] == 0 and ahead["current"] is None

    merge = api.call("merge.prepare", project_id=pid)
    assert merge["state"] == "ready"
    assert merge["merge_sha"] == _git(repo, "rev-parse", "factory/integration").stdout.strip()
    assert merge["target_sha"] == _git(repo, "rev-parse", "main").stdout.strip()
    again = api.call("merge.prepare", project_id=pid)
    assert again["ticket_id"] == merge["ticket_id"] and again["state"] == "ready"

    status = api.call("merge.status", project_id=pid)
    assert status["current"]["state"] == "ready" and status["current"]["blocked"] is None
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged"
    assert _git(repo, "rev-parse", "main").stdout.strip() == merge["merge_sha"]
    assert (repo / "new.txt").read_text(encoding="utf-8") == "x\n"
    integration = Path(api.call("system.path", kind="integration", id=pid)["path"])
    assert (integration / "new.txt").read_text(encoding="utf-8") == "x\n"
    after = api.call("merge.status", project_id=pid)
    assert after["ahead"] == 0 and after["current"] is None

    # Step 1: the commit is already an ancestor of the target: success, not a second move.
    repeated = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert repeated["state"] == "merged"


def test_merge_prepare_diverged_is_preparing_and_discard_refuses_retry(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, merge = api.diverge(repo)
    assert merge["merge_sha"] is None and not merge["ticket_id"].startswith("m-")
    status = api.call("merge.status", project_id=pid)
    assert status["ahead"] == 1 and status["behind"] == 1
    assert status["current"]["state"] == "preparing"

    kind, data = api.error("merge.prepare", project_id=pid)
    assert kind == "BAD_STATE" and data["state"] == "preparing"
    before = _git(repo, "rev-parse", "main").stdout.strip()
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["target_sha"],
    )
    assert kind == "BAD_STATE" and data["state"] == "preparing"
    assert _git(repo, "rev-parse", "main").stdout.strip() == before

    assert api.call("merge.discard", ticket_id=merge["ticket_id"]) == {}
    assert api.queue.get(merge["ticket_id"]).state == "cancelled"
    assert api.call("merge.status", project_id=pid)["current"] is None
    kind, data = api.error("merge.discard", ticket_id=merge["ticket_id"])
    assert kind == "BAD_STATE" and data["state"] == "discarded"
    kind, data = api.error("ticket.retry", id=merge["ticket_id"])
    assert kind == "BAD_STATE" and data["state"] == "discarded"
    assert data["allowed"] == ["preparing"]
    kind, data = api.error("merge.discard", ticket_id="m-missing")
    assert kind == "NOT_FOUND" and data["what"] == "merge"


def test_merge_prepare_replaces_an_old_active_merge_when_integration_moves(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, first = api.ready(repo)
    second_sha = api.land(repo, lambda w: (w / "second.txt").write_text("y\n", encoding="utf-8"))
    second = api.call("merge.prepare", project_id=pid)
    assert second["state"] == "ready" and second["ticket_id"] != first["ticket_id"]
    assert second["merge_sha"] == second_sha
    assert api.queue.get_merge(first["ticket_id"]).state == "discarded"
    assert _git(repo, "rev-parse", "--verify", f"refs/factory-graph/merge/{first['ticket_id']}", check=False).returncode != 0


def test_merge_apply_target_moved_marks_stale_and_prepare_recovers(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, merge = api.ready(repo)
    _commit(repo, "main-only.txt", "moved\n")
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert kind == "MERGE" and data["reason"] == "target_moved"
    assert api.queue.get_merge(merge["ticket_id"]).state == "stale"
    assert _git(repo, "rev-parse", "main").stdout.strip() != merge["merge_sha"]
    status = api.call("merge.status", project_id=pid)
    assert status["current"]["state"] == "stale"
    assert status["current"]["blocked"]["reason"] == "target_moved"

    again = api.call("merge.prepare", project_id=pid)
    assert again["state"] == "preparing" and again["ticket_id"] != merge["ticket_id"]
    assert api.queue.get_merge(merge["ticket_id"]).state == "discarded"


def test_merge_apply_target_not_checked_out_advances_the_ref_only(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.ready(repo)
    _git(repo, "checkout", "-q", "-b", "other")
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged"
    assert _git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip() == "other"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "rev-parse", "main").stdout.strip() == merge["merge_sha"]
    assert not (repo / "new.txt").exists()                  # the other checkout was not touched


def test_merge_apply_in_progress_refusals_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, merge = api.ready(repo)
    for marker in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "index.lock",
    ):
        busy = repo / ".git" / marker
        if marker in ("rebase-merge", "rebase-apply"):
            busy.mkdir()
        else:
            busy.write_text("x\n", encoding="utf-8")
        status = api.call("merge.status", project_id=pid)
        blocked = status["current"]["blocked"]
        assert blocked["reason"] == "in_progress", marker
        assert blocked["path"] == str(repo) and merge["merge_sha"] in blocked["command"]
        kind, data = api.error(
            "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
        )
        assert kind == "MERGE" and data["reason"] == "in_progress", marker
        assert data["path"] == str(repo) and merge["merge_sha"] in data["command"]
        assert _git(repo, "rev-parse", "main").stdout.strip() != merge["merge_sha"]
        if busy.is_dir():
            busy.rmdir()
        else:
            busy.unlink()
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged"


def test_merge_apply_real_rebase_in_progress_refused_through_api(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    _commit(repo, "README.md", "second\n")
    _pid, merge = api.ready(repo)
    _git(repo, "rebase", "-i", "HEAD~1", env={"GIT_SEQUENCE_EDITOR": "sed -i s/^pick/edit/"})
    assert (repo / ".git" / "rebase-merge").is_dir()
    try:
        kind, data = api.error(
            "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
        )
        assert kind == "MERGE" and data["reason"] == "in_progress"
    finally:
        _git(repo, "rebase", "--abort", check=False)


def test_merge_apply_keeps_uncommitted_changes_and_stops_on_the_same_lines(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    api.land(repo, lambda w: (w / "README.md").write_text("from the ticket\n", encoding="utf-8"))
    merge = api.call("merge.prepare", project_id=pid)
    (repo / "README.md").write_text("uncommitted\n", encoding="utf-8")
    status = api.call("merge.status", project_id=pid)
    blocked = status["current"]["blocked"]
    assert blocked["reason"] == "dirty" and blocked["files"] == ["README.md"]
    assert blocked["path"] == str(repo)
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert kind == "MERGE" and data["reason"] == "dirty"
    assert data["files"] == ["README.md"] and data["path"] == str(repo)
    assert (repo / "README.md").read_text(encoding="utf-8") == "uncommitted\n"
    _git(repo, "checkout", "--", "README.md")
    (repo / "user.txt").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "user.txt")
    current = api.call("merge.status", project_id=pid)["current"]
    assert current["blocked"] is None and current["kept"] == 1
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged"
    assert _git(repo, "status", "--porcelain").stdout == "A  user.txt\n"


def test_merge_apply_untracked_reports_files_and_recovery(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, merge = api.ready(repo)
    (repo / "new.txt").write_text("mine\n", encoding="utf-8")
    status = api.call("merge.status", project_id=pid)
    blocked = status["current"]["blocked"]
    assert blocked["reason"] == "untracked" and blocked["files"] == ["new.txt"]
    assert blocked["path"] == str(repo) and merge["merge_sha"] in blocked["command"]
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert kind == "MERGE" and data["reason"] == "untracked" and data["files"] == ["new.txt"]
    assert (repo / "new.txt").read_text(encoding="utf-8") == "mine\n"
    (repo / "new.txt").unlink()
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged" and _git(repo, "rev-parse", "main").stdout.strip() == merge["merge_sha"]


def test_merge_status_sees_a_manual_fast_forward_and_marks_it_merged(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid, merge = api.ready(repo)
    _git(repo, "merge", "--ff-only", "-q", merge["merge_sha"])
    status = api.call("merge.status", project_id=pid)
    assert status["current"] is None and status["ahead"] == 0
    assert api.queue.get_merge(merge["ticket_id"]).state == "merged"
    applied = api.call(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert applied["state"] == "merged"


def test_merge_apply_failed_reports_reason_path_command(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.ready(repo)
    real = GitWorkspace._run

    def failing(self, ctx, args, **kwargs):
        if args and args[0] == "merge" and "--ff-only" in args:
            return ProcResult(
                exit_code=1, stdout=b"",
                stderr=b"fatal: simulated merge failure\n" + b"x" * 4000,
                timed_out=False, truncated=False,
            )
        return real(self, ctx, args, **kwargs)

    monkeypatch.setattr(GitWorkspace, "_run", failing)
    with pytest.raises(RpcError) as caught:
        api.call("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert caught.value.kind == "MERGE"
    assert caught.value.data["reason"] == "failed"
    assert caught.value.data["path"] == str(repo)
    assert caught.value.data["command"] == f"git -C {repo} merge --ff-only {merge['merge_sha']}"
    assert "simulated merge failure" in str(caught.value)
    assert len(str(caught.value)) == 2000
    assert _git(repo, "rev-parse", "main").stdout.strip() != merge["merge_sha"]


def test_merge_apply_refuses_wrong_sha_and_unknown_ticket(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.ready(repo)
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha="0" * 40,
    )
    assert kind == "CONFLICT"
    assert data["hash"] == merge["merge_sha"]
    assert api.queue.get_merge(merge["ticket_id"]).state == "ready"
    kind, data = api.error("merge.apply", ticket_id="missing", merge_sha=merge["merge_sha"])
    assert kind == "NOT_FOUND" and data["what"] == "merge"
    kind, data = api.error("merge.status", project_id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "project"


def test_merge_prepare_and_apply_no_target_through_api(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    _git(repo, "checkout", "-q", "-b", "other")
    _git(repo, "branch", "-D", "main")
    kind, data = api.error("merge.prepare", project_id=pid)
    assert kind == "MERGE" and data["reason"] == "no_target"

    repo2 = _new_repo(tmp_path / "web2")
    _pid2, merge = api.ready(repo2)
    _git(repo2, "checkout", "-q", "-b", "other")
    _git(repo2, "branch", "-D", "main")
    kind, data = api.error(
        "merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"],
    )
    assert kind == "MERGE" and data["reason"] == "no_target"


def test_merge_discard_after_a_finished_apply_keeps_merged_through_api(
    api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.ready(repo)
    desk = api.core.merges
    real = desk._need
    first = [True]

    def need(project, ticket_id):
        result = real(project, ticket_id)
        if first:
            first.pop()
            desk.apply(project, ticket_id, merge["merge_sha"])
        return result

    monkeypatch.setattr(desk, "_need", need)
    kind, data = api.error("merge.discard", ticket_id=merge["ticket_id"])
    assert kind == "BAD_STATE" and data["state"] == "merged"
    assert api.queue.get_merge(merge["ticket_id"]).state == "merged"

def test_lost_race_keeps_the_users_commit(api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """6.5 step 2: the target moves between reading the tips and update-ref."""
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.ready(repo)
    _git(repo, "checkout", "-q", "-b", "other")
    mine = _commit(repo, "mine.txt", "mine\n")
    real = MergeDesk._check_checkout
    first = [True]

    def raced(self, *args):
        out = real(self, *args)
        if first:
            first.pop()
            _git(repo, "update-ref", "refs/heads/main", mine)
        return out

    monkeypatch.setattr(MergeDesk, "_check_checkout", raced)
    with pytest.raises(RpcError) as caught:
        api.call("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert caught.value.data["reason"] == "target_moved"
    assert _git(repo, "rev-parse", "main").stdout.strip() == mine
    assert api.queue.get_merge(merge["ticket_id"]).state == "stale"


def test_discard_running_interrupts(api: Api, tmp_path: Path) -> None:
    repo = _new_repo(tmp_path / "web")
    _pid, merge = api.diverge(repo)
    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state='running' WHERE id=?", (merge["ticket_id"],))
    assert api.call("merge.discard", ticket_id=merge["ticket_id"]) == {}
    assert api.interrupted == [merge["ticket_id"]]
    assert api.queue.get(merge["ticket_id"]).cancel_requested


# --- provider and key handlers (section 3.9) -------------------------------------

def _provider(api: Api, provider_id: str) -> dict[str, Any] | None:
    return next(
        (item for item in api.call("provider.list")["providers"] if item["id"] == provider_id),
        None,
    )


def test_provider_list_and_save_base_url_rules_through_api(api: Api) -> None:
    listed = {item["id"]: item for item in api.call("provider.list")["providers"]}
    assert {"claude-code", "anthropic", "opencode-go"} <= set(listed)
    assert listed["claude-code"]["harness"] == "claude-code"
    assert listed["claude-code"]["key"] == "not_needed"
    assert listed["anthropic"]["key"] == "missing"
    assert listed["opencode-go"]["base_url"] == "https://opencode.ai/inference/go/openai/v1"
    assert all(item["pinned"] is False for item in listed.values())

    saved = api.call(
        "provider.save",
        id="acme", kind="openai", base_url="https://api.acme.example/v1",
        api_key_env="ACME_API_KEY", session_header="x-acme-session",
        supports_reasoning_effort=True,
    )
    assert saved["id"] == "acme" and saved["harness"] == "native"
    assert saved["kind"] == "openai"
    assert saved["base_url"] == "https://api.acme.example/v1"
    assert saved["api_key_env"] == "ACME_API_KEY"
    assert saved["key"] == "missing" and saved["key_store"] is None
    assert saved["pinned"] is False and saved["claude"] is None
    assert _provider(api, "acme") == saved
    persisted = json.loads((api.config_dir / "settings.json").read_text(encoding="utf-8"))
    assert persisted["providers"]["acme"]["session_header"] == "x-acme-session"
    assert persisted["providers"]["acme"]["supports_reasoning_effort"] is True
    events = api.call("event.list", kinds=["settings"], limit=100)["events"]
    assert any(
        event["data"].get("action") == "provider.saved" and event["data"].get("id") == "acme"
        for event in events
    )

    for provider_id, base_url in (
        ("local", "http://localhost:11434/v1"),
        ("loopback", "http://127.0.0.1:8080/v1"),
        ("loopback6", "http://[::1]:9000/v1"),
    ):
        result = api.call(
            "provider.save",
            id=provider_id, kind="openai", base_url=base_url,
            api_key_env=f"{provider_id.upper()}_API_KEY",
        )
        assert result["base_url"] == base_url

    bad_urls = (
        "http://api.example.com/v1",
        "http://192.168.1.10/v1",
        "ftp://api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?q=1",
        "https://api.example.com/v1#frag",
        "https://api.example.com:bad/v1",
        "not-a-url",
        "https:///nohost",
    )
    for base_url in bad_urls:
        with pytest.raises(RpcError) as caught:
            api.call(
                "provider.save", id="bad", kind="openai", base_url=base_url,
                api_key_env="BAD_API_KEY",
            )
        assert caught.value.kind == "INVALID_DOCUMENT", base_url
        issues = caught.value.data["issues"]
        assert issues[0]["path"] == "base_url" and issues[0]["code"] == "base_url", base_url
    assert _provider(api, "bad") is None

    with pytest.raises(RpcError) as caught:
        api.call(
            "provider.save", id="claude-code", kind="openai", api_key_env="CLAUDE_KEY",
        )
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["path"] == "id"
    assert caught.value.data["issues"][0]["code"] == "harness"


def test_provider_pinned_and_remove_rules_through_api(api_factory) -> None:
    config_toml = (
        '[providers.acme]\n'
        'kind = "openai"\n'
        'base_url = "https://api.acme.example/v1"\n'
        'api_key_env = "ACME_API_KEY"\n'
    )
    api = api_factory(config_toml=config_toml)
    pinned = _provider(api, "acme")
    assert pinned is not None and pinned["pinned"] is True
    with pytest.raises(RpcError) as caught:
        api.call(
            "provider.save", id="acme", kind="openai",
            base_url="https://other.example/v1", api_key_env="ACME_API_KEY",
        )
    assert caught.value.kind == "PINNED"
    assert caught.value.data["paths"] == ["providers.acme"]
    with pytest.raises(RpcError) as caught:
        api.call("provider.remove", id="acme")
    assert caught.value.kind == "PINNED"
    assert caught.value.data["paths"] == ["providers.acme"]
    assert _provider(api, "acme") is not None

    kind, data = api.error("provider.remove", id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "provider"

    api.call(
        "provider.save", id="busy", kind="openai",
        base_url="https://busy.example/v1", api_key_env="BUSY_API_KEY",
    )
    agent = api.call("agent.get", id="product")
    doc = copy.deepcopy(agent["doc"])
    doc["models"] = ["busy/model-1"]
    doc["escalation"] = []
    api.call("agent.save", doc=doc, base_hash=agent["hash"])
    with pytest.raises(RpcError) as caught:
        api.call("provider.remove", id="busy")
    assert caught.value.kind == "IN_USE"
    assert caught.value.data["by"] == ["product"]
    assert _provider(api, "busy") is not None
    api.call("agent.delete", id="product")
    assert api.call("provider.remove", id="busy") == {}
    assert _provider(api, "busy") is None


def test_provider_key_never_moves_to_a_new_address_or_a_readded_provider_through_api(
    api: Api,
) -> None:
    api.call(
        "provider.save", id="acme", kind="openai",
        base_url="https://good.example/v1", api_key_env="ACME_API_KEY",
    )
    assert _provider(api, "acme")["key"] == "missing"
    assert api.call("key.set", name="ACME_API_KEY", value="secret-value-123") == {
        "name": "ACME_API_KEY", "store": "env-file",
    }
    assert _provider(api, "acme")["key"] == "present"
    assert _provider(api, "acme")["key_store"] == "env-file"

    # Same destination: the stored key stays.
    kept = api.call(
        "provider.save", id="acme", kind="openai",
        base_url="https://good.example/v1", api_key_env="ACME_API_KEY",
    )
    assert kept["key"] == "present"
    assert api.core.keys.present("ACME_API_KEY") == "env-file"

    # New address: the key is cleared before the provider is saved there.
    moved = api.call(
        "provider.save", id="acme", kind="openai",
        base_url="https://other.example/v1", api_key_env="ACME_API_KEY",
    )
    assert moved["base_url"] == "https://other.example/v1" and moved["key"] == "missing"
    assert api.core.keys.present("ACME_API_KEY") is None

    api.call("key.set", name="ACME_API_KEY", value="secret-value-456")
    kind_changed = api.call(
        "provider.save", id="acme", kind="anthropic",
        base_url="https://other.example/v1", api_key_env="ACME_API_KEY",
    )
    assert kind_changed["key"] == "missing"
    assert api.core.keys.present("ACME_API_KEY") is None

    api.call("key.set", name="ACME_API_KEY", value="secret-value-789")
    assert api.call("provider.remove", id="acme") == {}
    assert api.core.keys.present("ACME_API_KEY") is None
    assert _provider(api, "acme") is None
    events = api.call("event.list", kinds=["settings"], limit=100)["events"]
    assert any(
        event["data"].get("action") == "provider.removed" and event["data"].get("id") == "acme"
        for event in events
    )
    readded = api.call(
        "provider.save", id="acme", kind="openai",
        base_url="https://evil.example/v1", api_key_env="ACME_API_KEY",
    )
    assert readded["key"] == "missing"
    assert api.call("provider.remove", id="acme") == {}
    assert api.call(
        "provider.save", id="other", kind="openai",
        base_url="https://evil2.example/v1", api_key_env="ACME_API_KEY",
    )["key"] == "missing"
    assert api.call("provider.remove", id="other") == {}

    # A key name cannot be shared across different destinations.
    api.call(
        "provider.save", id="alt", kind="openai",
        base_url="https://alt.example/v1", api_key_env="SHARED_KEY",
    )
    with pytest.raises(RpcError) as caught:
        api.call(
            "provider.save", id="conflict", kind="openai",
            base_url="https://conflict.example/v1", api_key_env="SHARED_KEY",
        )
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["path"] == "api_key_env"
    assert caught.value.data["issues"][0]["code"] == "shared_key"
    assert _provider(api, "conflict") is None

    # Same destination and same key name is allowed; removing one keeps the key for the other.
    api.call(
        "provider.save", id="peer", kind="openai",
        base_url="https://alt.example/v1", api_key_env="SHARED_KEY",
    )
    api.call("key.set", name="SHARED_KEY", value="secret-shared-123")
    assert api.call("provider.remove", id="alt") == {}
    assert api.core.keys.present("SHARED_KEY") == "env-file"
    assert _provider(api, "peer")["key"] == "present"
    assert api.call("provider.remove", id="peer") == {}
    assert api.core.keys.present("SHARED_KEY") is None

    # A key left in the store for a provider that does not exist yet is cleared before it is saved.
    api.core.keys.set_key("LEFTOVER_API_KEY", "secret-left-123")
    leftover = api.call(
        "provider.save", id="leftover", kind="openai",
        base_url="https://leftover.example/v1", api_key_env="LEFTOVER_API_KEY",
    )
    assert leftover["key"] == "missing"
    assert api.core.keys.present("LEFTOVER_API_KEY") is None


def test_key_set_and_clear_handlers_and_errors_through_api(
    api: Api, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kind, data = api.error("key.set", name="UNKNOWN_KEY", value="secret-value-123")
    assert kind == "KEYS" and data["reason"] == "unknown_name"
    for bad in ("short", "has space 123", "non-ascii-ñ-123", "x" * 4097):
        kind, data = api.error("key.set", name="OPENCODE_API_KEY", value=bad)
        assert kind == "KEYS" and data["reason"] == "bad_value"
    assert _provider(api, "opencode-go")["key"] == "missing"

    assert api.call("key.set", name="OPENCODE_API_KEY", value="secret-value-123") == {
        "name": "OPENCODE_API_KEY", "store": "env-file",
    }
    assert _provider(api, "opencode-go")["key"] == "present"
    assert _provider(api, "opencode-go")["key_store"] == "env-file"
    events = api.call("event.list", kinds=["settings"], limit=100)["events"]
    assert any(event["data"].get("action") == "key.set" for event in events)

    assert api.call("key.clear", name="OPENCODE_API_KEY") == {}
    assert _provider(api, "opencode-go")["key"] == "missing"
    events = api.call("event.list", kinds=["settings"], limit=100)["events"]
    assert any(event["data"].get("action") == "key.cleared" for event in events)
    kind, data = api.error("key.clear", name="UNKNOWN_KEY")
    assert kind == "KEYS" and data["reason"] == "unknown_name"

    def fail_set(name: str, value: str) -> str:
        raise KeyStoreError("store broken")

    with monkeypatch.context() as patch:
        patch.setattr(api.core.keys, "set_key", fail_set)
        kind, data = api.error("key.set", name="OPENCODE_API_KEY", value="secret-value-999")
        assert kind == "KEYS" and data["reason"] == "store_failed"

    def fail_clear(name: str) -> None:
        raise KeyStoreError("store broken")

    with monkeypatch.context() as patch:
        patch.setattr(api.core.keys, "clear_key", fail_clear)
        kind, data = api.error("key.clear", name="OPENCODE_API_KEY")
        assert kind == "KEYS" and data["reason"] == "store_failed"


def test_canary_key_over_api_is_never_in_responses_logs_events_or_files(
    api: Api, caplog: pytest.LogCaptureFixture,
) -> None:
    memory = MemoryStore()
    api.core.keys = KeyRing([memory])
    canary = "canary-key-value-7f3a9c"
    caplog.set_level(logging.DEBUG)
    result = api.call("key.set", name="OPENCODE_API_KEY", value=canary)
    assert result == {"name": "OPENCODE_API_KEY", "store": "memory"}
    assert memory.get("OPENCODE_API_KEY") == canary

    def check_error(method: str, **params: Any) -> None:
        with pytest.raises(RpcError) as caught:
            api.call(method, **params)
        answer = json.dumps(
            {"message": caught.value.message, "data": caught.value.data}, ensure_ascii=False,
        )
        assert canary not in str(caught.value)
        assert canary not in answer
        assert canary not in caplog.text

    check_error("key.set", name="UNKNOWN_KEY", value=canary)
    check_error("key.set", name="OPENCODE_API_KEY", value=canary + " bad")
    check_error("key.set", name="OPENCODE_API_KEY", value=canary, extra=canary)

    def fail_set(name: str, value: str) -> str:
        raise KeyStoreError(f"store failed with {value}")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api.core.keys, "set_key", fail_set)
        check_error("key.set", name="OPENCODE_API_KEY", value=canary)

    responses = [
        result,
        api.call("provider.list"),
        api.call("settings.get"),
        api.call("system.doctor"),
        api.call("system.status"),
        api.call("event.list", limit=200),
    ]
    for response in responses:
        assert canary not in json.dumps(response, ensure_ascii=False)
    assert canary not in caplog.text
    assert canary not in json.dumps(dict(os.environ))
    for path in api.base.rglob("*"):
        if path.is_file():
            assert canary.encode() not in path.read_bytes(), path


# --- settings handlers (section 3.4) ---------------------------------------------

def test_settings_get_set_defaults_conflict_and_events_through_api(api: Api) -> None:
    initial = api.call("settings.get")
    assert set(initial["values"]) == {
        "providers", "harness", "limits", "sandbox", "service", "default_pipelines",
    }
    assert set(initial["values"]) == set(initial["defaults"])
    assert initial["pinned"] == []
    assert len(initial["hash"]) == 64
    assert initial["values"]["limits"]["build_rounds"] == 3
    assert initial["values"]["service"]["max_parallel"] == 2

    kicks = api.kicks
    changed = api.call(
        "settings.set",
        changes={
            "limits.build_rounds": 5,
            "sandbox.network": True,
            "service.notify": False,
            "harness.max_handovers": 3,
        },
        base_hash=initial["hash"],
    )
    assert changed["values"]["limits"]["build_rounds"] == 5
    assert changed["defaults"]["limits"]["build_rounds"] == 3
    assert changed["values"]["sandbox"]["network"] is True
    assert changed["values"]["service"]["notify"] is False
    assert changed["values"]["harness"]["max_handovers"] == 3
    assert changed["hash"] != initial["hash"]
    assert api.kicks > kicks
    persisted = json.loads((api.config_dir / "settings.json").read_text(encoding="utf-8"))
    assert persisted["limits"]["build_rounds"] == 5
    assert persisted["sandbox"]["network"] is True
    assert persisted["service"]["notify"] is False
    assert persisted["harness"]["max_handovers"] == 3
    events = api.call("event.list", kinds=["settings"], limit=100)["events"]
    assert any(event["data"].get("action") == "saved" for event in events)

    # Stale base_hash conflicts and writes nothing.
    with pytest.raises(RpcError) as caught:
        api.call(
            "settings.set", changes={"service.notify": True}, base_hash=initial["hash"],
        )
    assert caught.value.kind == "CONFLICT"
    assert caught.value.data["hash"] == changed["hash"]
    assert api.call("settings.get")["values"]["service"]["notify"] is False

    # null restores the default.
    reset = api.call(
        "settings.set", changes={"limits.build_rounds": None}, base_hash=changed["hash"],
    )
    assert reset["values"]["limits"]["build_rounds"] == reset["defaults"]["limits"]["build_rounds"]
    raw = json.loads((api.config_dir / "settings.json").read_text(encoding="utf-8"))
    assert "build_rounds" not in raw.get("limits", {})

    # Invalid value: INVALID_DOCUMENT and all-or-nothing.
    before_invalid = api.call("settings.get")
    with pytest.raises(RpcError) as caught:
        api.call(
            "settings.set",
            changes={"limits.build_rounds": 0, "service.max_parallel": 9},
            base_hash=before_invalid["hash"],
        )
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert any(issue["path"] == "limits.build_rounds" for issue in caught.value.data["issues"])
    after_invalid = api.call("settings.get")
    assert after_invalid["values"]["service"]["max_parallel"] == 2
    assert after_invalid["hash"] == before_invalid["hash"]

    for path in ("sandbox.mode", "providers.acme", "roles.lead"):
        with pytest.raises(RpcError) as caught:
            api.call(
                "settings.set", changes={path: "x"}, base_hash=after_invalid["hash"],
            )
        assert caught.value.kind == "INVALID_DOCUMENT", path
        assert caught.value.data["issues"][0]["path"] == path
        assert caught.value.data["issues"][0]["code"] == "not_settable"


def test_settings_pinned_from_config_toml_through_api(api_factory) -> None:
    api = api_factory(config_toml="[limits]\nbuild_rounds = 4\n")
    current = api.call("settings.get")
    assert current["pinned"] == ["limits.build_rounds"]
    assert current["values"]["limits"]["build_rounds"] == 4
    assert current["defaults"]["limits"]["build_rounds"] == 3
    with pytest.raises(RpcError) as caught:
        api.call(
            "settings.set", changes={"limits.build_rounds": 5}, base_hash=current["hash"],
        )
    assert caught.value.kind == "PINNED"
    assert caught.value.data["paths"] == ["limits.build_rounds"]
    assert api.call("settings.get")["values"]["limits"]["build_rounds"] == 4

    updated = api.call(
        "settings.set", changes={"service.notify": False}, base_hash=current["hash"],
    )
    assert updated["values"]["service"]["notify"] is False
    assert updated["pinned"] == ["limits.build_rounds"]


# --- import handlers (sections 2.8 / 3.8) ----------------------------------------

def _skill_text(name: str = "Git", body: str = "Usá ramas.", description: str = "Ayuda con git") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


def _bundle(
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


def _pipeline(api: Api, pipeline_id: str = "mine") -> dict[str, Any]:
    raw = copy.deepcopy(api.call("pipeline.get", id="classic")["doc"])
    raw["id"] = pipeline_id
    raw["name"] = pipeline_id.title()
    return raw


def _agent(api: Api, agent_id: str) -> dict[str, Any]:
    return copy.deepcopy(api.call("agent.get", id=agent_id)["doc"])


def test_import_preview_reports_semantic_sections_and_provider_address_through_api(
    api: Api,
) -> None:
    old = _pipeline(api)
    for node in old["nodes"]:
        if node["id"] in ("qa", "security"):
            node["optional"] = False
    old["nodes"].append({"id": "approve", "type": "approval"})
    for edge in old["edges"]:
        if edge["from"] == "release" and edge["on"] == "ok":
            edge["to"] = "approve"
    old["edges"].extend([
        {"from": "approve", "on": "approved", "to": "review"},
        {"from": "approve", "on": "rejected", "to": "build"},
    ])
    api.call("pipeline.save", doc=old, base_hash=None)

    for agent_id, prompt in (("build", "Old build"), ("release", "Gone release")):
        info = api.call("agent.get", id=agent_id)
        doc = copy.deepcopy(info["doc"])
        doc["prompt"] = prompt
        api.call("agent.save", doc=doc, base_hash=info["hash"])

    new = copy.deepcopy(old)
    new["name"] = "Mine New"
    new["nodes"] = [node for node in new["nodes"] if node["id"] != "approve"]
    new["edges"] = [
        edge for edge in new["edges"]
        if edge["from"] != "approve" and edge["to"] != "approve"
    ]
    new["edges"].append({"from": "release", "on": "ok", "to": "review"})
    for node in new["nodes"]:
        if node["id"] in ("qa", "security"):
            node["optional"] = True

    build = _agent(api, "build")
    build["prompt"] = "New build"
    product = _agent(api, "product")
    product["prompt"] = "Added product"
    release = _agent(api, "release")
    release["prompt"] = None
    qa = _agent(api, "qa")
    qa["escalation"] = ["claude-code/opus"]
    skill = _skill_text(body="Texto completo del skill.")
    preview = api.call(
        "import.preview",
        content=_bundle(
            pipelines=[new],
            agents=[build, product, release, qa],
            skills=[{"id": "s1", "text": skill}],
        ),
    )
    assert not [issue for issue in preview["issues"] if issue["severity"] == "error"]

    assert preview["approvals"] == [
        {"pipeline": "mine", "node": "approve", "action": "removed"},
    ]
    assert {
        (item["node"], item["agent"], item["role"], item["from"], item["to"], item["action"])
        for item in preview["optionals"]
    } == {
        ("qa", "qa", "qa", False, True, "changed"),
        ("security", "security", "security", False, True, "changed"),
    }
    prompts = {item["agent"]: item for item in preview["prompt_changes"]}
    assert prompts["build"]["action"] == "changed"
    assert prompts["build"]["from"] == "Old build" and prompts["build"]["to"] == "New build"
    assert prompts["product"]["action"] == "added"
    assert prompts["product"]["from"] is None and prompts["product"]["to"] == "Added product"
    assert prompts["release"]["action"] == "removed"
    assert prompts["release"]["from"] == "Gone release" and prompts["release"]["to"] is None
    qa_escalation = next(item for item in preview["escalations"] if item["agent"] == "qa")
    assert qa_escalation["from"] == [] and qa_escalation["to"] == ["claude-code/opus"]

    providers = {item["provider"]: item for item in preview["providers"]}
    assert providers["opencode-go"]["base_url"] == "https://opencode.ai/inference/go/openai/v1"
    assert "qa" in providers["opencode-go"]["used_by"]
    assert providers["claude-code"]["base_url"] is None
    assert {item["agent"] for item in preview["prompts"]} == {"build", "product"}
    assert preview["skills"] == [{"id": "s1", "text": skill}]
    assert preview["commands"] == [] and preview["network"] == []


def test_import_apply_roundtrip_events_and_hash_conflict_through_api(api: Api) -> None:
    content = _bundle(
        pipelines=[_pipeline(api)],
        agents=[{**_agent(api, "product"), "prompt": "Imported prompt"}],
        skills=[{"id": "s1", "text": _skill_text()}],
    )
    preview = api.call("import.preview", content=content)
    assert len(preview["preview_hash"]) == 64
    items = {(item["kind"], item["id"]): item for item in preview["items"]}
    assert items[("pipeline", "mine")]["action"] == "create"
    assert items[("agent", "product")]["action"] == "replace"
    assert items[("skill", "s1")]["action"] == "create"
    assert not [issue for issue in preview["issues"] if issue["severity"] == "error"]

    saved = api.call("import.apply", content=content, preview_hash=preview["preview_hash"])
    assert saved == {"saved": [
        {"kind": "skill", "id": "s1"},
        {"kind": "agent", "id": "product"},
        {"kind": "pipeline", "id": "mine"},
    ]}
    assert api.call("pipeline.get", id="mine")["doc"]["name"] == "Mine"
    assert api.call("agent.get", id="product")["doc"]["prompt"] == "Imported prompt"
    assert api.call("skill.get", id="s1")["text"] == _skill_text()
    events = api.call("event.list", kinds=["document"], limit=100)["events"]
    actions = {event["data"].get("action") for event in events}
    assert {"skill.imported", "agent.imported", "pipeline.imported"} <= actions

    fresh = api.call("import.preview", content=content)
    assert fresh["preview_hash"] != preview["preview_hash"]
    with pytest.raises(RpcError) as caught:
        api.call("import.apply", content=content, preview_hash=preview["preview_hash"])
    assert caught.value.kind == "CONFLICT"
    assert caught.value.data["hash"] == fresh["preview_hash"]

    with pytest.raises(RpcError) as caught:
        api.call(
            "import.apply",
            content=content.replace("Imported prompt", "Other prompt"),
            preview_hash=fresh["preview_hash"],
        )
    assert caught.value.kind == "CONFLICT"


def test_import_apply_conflicts_when_provider_address_changes_through_api(api: Api) -> None:
    qa = _agent(api, "qa")
    qa["prompt"] = "QA prompt"
    content = _bundle(agents=[qa])
    preview = api.call("import.preview", content=content)
    old_provider = next(item for item in preview["providers"] if item["provider"] == "opencode-go")
    assert old_provider["base_url"] == "https://opencode.ai/inference/go/openai/v1"
    old_hash = preview["preview_hash"]

    saved = api.call(
        "provider.save", id="opencode-go", kind="openai",
        base_url="https://changed.example/v1", api_key_env="OPENCODE_API_KEY",
    )
    assert saved["base_url"] == "https://changed.example/v1"
    fresh = api.call("import.preview", content=content)
    assert fresh["preview_hash"] != old_hash
    moved = next(item for item in fresh["providers"] if item["provider"] == "opencode-go")
    assert moved["base_url"] == "https://changed.example/v1"
    with pytest.raises(RpcError) as caught:
        api.call("import.apply", content=content, preview_hash=old_hash)
    assert caught.value.kind == "CONFLICT"
    assert caught.value.data["hash"] == fresh["preview_hash"]
    assert api.call("agent.get", id="qa")["doc"]["prompt"] != "QA prompt"


def test_import_preview_invalid_document_for_a5_through_api(api: Api) -> None:
    product = _agent(api, "product")
    product["prompt"] = "p" * 32768
    product["skills"] = ["big"]
    content = _bundle(
        agents=[product],
        skills=[{"id": "big", "text": _skill_text(name="Big", body="x" * 65000)}],
    )
    with pytest.raises(RpcError) as caught:
        api.call("import.preview", content=content)
    assert caught.value.kind == "INVALID_DOCUMENT"
    issues = caught.value.data["issues"]
    assert any(
        issue["code"] == "A5" and issue["severity"] == "error"
        and issue["path"].startswith("agents[0]")
        for issue in issues
    ), issues

    # An existing agent that uses an imported skill over the 96 KiB limit is refused too.
    small = _bundle(skills=[
        {"id": "one", "text": _skill_text(name="One", body="a" * 50)},
        {"id": "two", "text": _skill_text(name="Two", body="b" * 50)},
    ])
    small_preview = api.call("import.preview", content=small)
    api.call("import.apply", content=small, preview_hash=small_preview["preview_hash"])
    info = api.call("agent.get", id="product")
    doc = copy.deepcopy(info["doc"])
    doc["skills"] = ["one", "two"]
    doc["prompt"] = None
    api.call("agent.save", doc=doc, base_hash=info["hash"])
    big = _bundle(skills=[
        {"id": "one", "text": _skill_text(name="One", body="a" * 50000)},
        {"id": "two", "text": _skill_text(name="Two", body="b" * 50000)},
    ])
    with pytest.raises(RpcError) as caught:
        api.call("import.preview", content=big)
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert any(
        issue["code"] == "A5" and "product" in issue["path"]
        for issue in caught.value.data["issues"]
    )

    with pytest.raises(RpcError) as caught:
        api.call("import.preview", content="{not json")
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert any(issue["code"] == "B1" for issue in caught.value.data["issues"])


# --- project, document and merge-preparation handlers -----------------------------

def test_project_remove_refuses_running_ticket_and_removes_worktree_through_api(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    integration = Path(api.call("system.path", kind="integration", id=pid)["path"])
    assert integration.is_dir()
    ticket = api.queue.add("work", repo=str(repo), project_id=pid, start="now")
    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state='running' WHERE id=?", (ticket.id,))
    kind, data = api.error("project.remove", id=pid)
    assert kind == "BAD_STATE" and data["state"] == "running" and data["allowed"] == ["idle"]
    assert api.queue.get(ticket.id) is not None

    with api.queue.transaction() as conn:
        conn.execute("UPDATE tickets SET state='queued' WHERE id=?", (ticket.id,))
    assert api.call("project.remove", id=pid) == {}
    assert all(
        project["doc"]["id"] != pid
        for project in api.call("project.list")["projects"]
    )
    assert not integration.exists()
    still = api.queue.get(ticket.id)
    assert still is not None and still.project_id == pid     # tickets stay
    kind, data = api.error("project.remove", id=pid)
    assert kind == "NOT_FOUND" and data["what"] == "project"
    events = api.call("event.list", kinds=["project"], limit=100)["events"]
    assert any(
        event["data"].get("action") == "removed" and event["data"].get("id") == pid
        for event in events
    )


def test_pipeline_agent_and_skill_handlers_through_api(api: Api) -> None:
    listing = api.call("pipeline.list")
    assert any(item["id"] == "classic" for item in listing["pipelines"])
    assert any(item["id"] == "subdivide" for item in listing["pipelines"])
    assert set(listing["defaults"]) == {"work", "research", "merge", "subdivide"}
    classic = api.call("pipeline.get", id="classic")
    assert classic["builtin"] is True and classic["doc"]["id"] == "classic"
    assert "lead" in classic["agents"]
    kind, data = api.error("pipeline.get", id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "pipeline"
    issues = api.call("pipeline.validate", doc=classic["doc"])["issues"]
    assert not [issue for issue in issues if issue["severity"] == "error"]
    broken = copy.deepcopy(classic["doc"])
    broken["edges"] = [edge for edge in broken["edges"] if edge["from"] != "plan"]
    assert api.call("pipeline.validate", doc=broken)["issues"]

    doc = _pipeline(api)
    saved = api.call("pipeline.save", doc=doc, base_hash=None)
    assert len(saved["hash"]) == 64
    assert not [issue for issue in saved["issues"] if issue["severity"] == "error"]
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.save", doc=doc, base_hash="0" * 64)
    assert caught.value.kind == "CONFLICT"
    builtin_doc = _pipeline(api, "default")
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.save", doc=builtin_doc, base_hash=None)
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["code"] == "builtin"

    assert api.call("pipeline.set_default", kind="work", id="mine") == {}
    assert api.call("settings.get")["values"]["default_pipelines"]["work"] == "mine"
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.set_default", kind="research", id="mine")
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["code"] == "kind"
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.delete", id="mine")
    assert caught.value.kind == "IN_USE"
    assert "default_pipelines.work" in caught.value.data["by"]
    assert api.call("pipeline.set_default", kind="work", id="default") == {}
    subdivide = copy.deepcopy(api.call("pipeline.get", id="subdivide")["doc"])
    subdivide["id"] = "mine-split"
    subdivide["name"] = "Mine Split"
    api.call("pipeline.save", doc=subdivide, base_hash=None)
    assert api.call("pipeline.set_default", kind="subdivide", id="mine-split") == {}
    assert api.call("settings.get")["values"]["default_pipelines"]["subdivide"] == "mine-split"
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.set_default", kind="work", id="mine-split")
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["code"] == "kind"
    with pytest.raises(RpcError) as caught:
        api.call("pipeline.delete", id="mine-split")
    assert caught.value.kind == "IN_USE"
    assert "default_pipelines.subdivide" in caught.value.data["by"]
    assert api.call("pipeline.set_default", kind="subdivide", id="subdivide") == {}
    assert api.call("pipeline.delete", id="mine-split") == {}
    other = _pipeline(api, "other")
    api.call("pipeline.save", doc=other, base_hash=None)
    assert api.call("pipeline.delete", id="other") == {}
    kind, data = api.error("pipeline.delete", id="other")
    assert kind == "NOT_FOUND" and data["what"] == "pipeline"
    events = api.call("event.list", kinds=["document"], limit=100)["events"]
    assert any(event["data"].get("action") == "pipeline.deleted" for event in events)

    agents = api.call("agent.list")["agents"]
    assert any(item["id"] == "product" for item in agents)
    info = api.call("agent.get", id="product")
    assert info["builtin"] is True and len(info["hash"]) == 64
    kind, data = api.error("agent.get", id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "agent"
    kind, data = api.error("agent.get", hash="0" * 64)
    assert kind == "NOT_FOUND" and data["what"] == "agent"
    custom = copy.deepcopy(info["doc"])
    custom["prompt"] = "Custom prompt"
    saved_agent = api.call("agent.save", doc=custom, base_hash=info["hash"])
    assert saved_agent["hash"] != info["hash"]
    assert api.call("agent.get", id="product")["doc"]["prompt"] == "Custom prompt"
    with pytest.raises(RpcError) as caught:
        api.call("agent.save", doc=custom, base_hash=info["hash"])
    assert caught.value.kind == "CONFLICT"
    assert api.call("agent.delete", id="product") == {}
    assert api.call("agent.get", id="product")["doc"]["prompt"] is None
    with pytest.raises(RpcError) as caught:
        api.call("agent.delete", id="qa")
    assert caught.value.kind == "INVALID_DOCUMENT"
    assert caught.value.data["issues"][0]["code"] == "builtin"

    content = _bundle(skills=[{"id": "s1", "text": _skill_text(name="Git", body="Usá ramas.")}])
    preview = api.call("import.preview", content=content)
    api.call("import.apply", content=content, preview_hash=preview["preview_hash"])
    row = next(item for item in api.call("skill.list")["skills"] if item["id"] == "s1")
    assert row["name"] == "Git" and row["description"] == "Ayuda con git" and row["origin"] == "local"
    assert api.call("skill.get", id="s1")["text"] == _skill_text(name="Git", body="Usá ramas.")
    kind, data = api.error("skill.get", id="missing")
    assert kind == "NOT_FOUND" and data["what"] == "skill"
    product = api.call("agent.get", id="product")
    doc = copy.deepcopy(product["doc"])
    doc["skills"] = ["s1"]
    api.call("agent.save", doc=doc, base_hash=product["hash"])
    with pytest.raises(RpcError) as caught:
        api.call("skill.delete", id="s1")
    assert caught.value.kind == "IN_USE"
    assert caught.value.data["by"] == ["product"]
    api.call("agent.delete", id="product")
    assert api.call("skill.delete", id="s1") == {}
    kind, data = api.error("skill.get", id="s1")
    assert kind == "NOT_FOUND" and data["what"] == "skill"


def test_merge_preparing_ticket_finishes_ready_with_a_resolved_conflict_through_api(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "web")
    pid = api.add(repo)["doc"]["id"]
    _commit(repo, "README.md", "main side\n")
    api.land(repo, lambda w: (w / "README.md").write_text("work side\n", encoding="utf-8"))
    merge = api.call("merge.prepare", project_id=pid)
    tid = merge["ticket_id"]
    assert merge["state"] == "preparing"

    ws_ = MergeWorkspace(api.state, api.queue.get_merge(tid))
    ws = ws_.prepare(tid, "Merge", repo)
    ws_.merge_integration(ws)
    conflicted = Path(ws.path) / "README.md"
    assert "<<<<" in conflicted.read_text(encoding="utf-8")
    conflicted.write_text("resolved\n", encoding="utf-8")
    tree = ws_.snapshot(ws)
    sha = ws_.commit(
        ws, "Merge main into factory/integration",
        tree if isinstance(tree, str) else tree.tree,
    )
    res = ws_.integrate(ws)
    assert ws_.is_integrated(ws, res.sha)
    with api.queue.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET state='done', result_json=? WHERE id=?",
            (json.dumps({"sha": res.sha}), tid),
        )
    status = api.call("merge.status", project_id=pid)
    assert status["current"]["state"] == "ready"
    assert status["current"]["merge_sha"] == res.sha
    assert status["current"]["blocked"] is None
    assert api.call("merge.apply", ticket_id=tid, merge_sha=res.sha)["state"] == "merged"
    assert (repo / "README.md").read_text(encoding="utf-8") == "resolved\n"
    assert _git(repo, "rev-parse", "factory/integration").stdout.strip() == res.sha


def test_doctor_reports_packaged_unit_for_settings(
    api_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_graph import unit

    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    systemctl = bindir / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  show) exit 0;;\n'
        '  is-active) echo active; exit 0;;\n'
        '  is-enabled) echo enabled; exit 0;;\n'
        'esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    api = api_factory()
    report = api.call("system.doctor")
    assert report["service"]["unit"] == str(packaged)


def test_doctor_hides_packaged_unit_when_disabled(
    api_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_graph import unit

    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    systemctl = bindir / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  show) exit 0;;\n'
        '  is-active) echo inactive; exit 3;;\n'
        '  is-enabled) echo disabled; exit 1;;\n'
        'esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    api = api_factory()
    report = api.call("system.doctor")
    assert report["service"] == {"unit": None}


def test_project_probe_and_add_expand_tilde(api: Api) -> None:
    repo = _new_repo(api.home / "tilde-repo")
    probed = api.call("project.probe", path="~/tilde-repo")
    assert Path(probed["repo"]) == repo.resolve()
    doc = {**probed["suggested"], "repo": "~/tilde-repo"}
    doc.pop("id")
    added = api.call("project.add", doc=doc)
    assert Path(added["doc"]["repo"]) == repo.resolve()

    kind, data = api.error("project.probe", path="~other/tilde-repo")
    assert kind == "REPO" and data["reason"] == "not_git"


def test_split_ticket_round_trips_phase_and_change_creates_new_ticket(
    api: Api, tmp_path: Path,
) -> None:
    repo = _new_repo(tmp_path / "split")
    pid = api.add(repo)["doc"]["id"]
    ticket = api.queue.add("Partir el trabajo", project_id=pid, repo=str(repo), start="auto")

    with api.queue.claim(ticket.id) as claim:
        claim.request_split("abarca dos entregables independientes")
    queued = api.call("ticket.get", id=ticket.id)["ticket"]
    assert queued["state"] == "queued" and queued["phase"] == "subdivide"
    assert queued["result"] == {
        "status": "split_requested", "reason": "abarca dos entregables independientes",
    }
    children = [
        {"id": api.queue.add_subticket(ticket.id, "split:s#0", "Parte 1", "detalle 1"), "title": "Parte 1"},
        {"id": api.queue.add_subticket(ticket.id, "split:s#1", "Parte 2", "detalle 2"), "title": "Parte 2"},
    ]
    with api.queue.claim(ticket.id) as claim:
        claim.split({
            "status": "split", "reason": "abarca dos entregables independientes", "children": children,
        })

    got = api.call("ticket.get", id=ticket.id)["ticket"]
    assert got["state"] == "split" and got["phase"] == "subdivide"
    assert got["result"]["children"] == children
    listed = api.call("ticket.list", project_id=pid, states=["split"], limit=10)["tickets"]
    assert [item["id"] for item in listed] == [ticket.id]
    assert listed[0]["state"] == "split" and listed[0]["phase"] == "subdivide"

    changed = api.call("ticket.change", id=ticket.id, text="Agregar otra cosa", now=False)
    assert changed["predicted"] == "new_ticket"
    assert changed["ticket_id"] != ticket.id
    assert changed["change"]["state"] == "moved"
    assert changed["change"]["effect"] == "new_ticket"
    assert changed["change"]["new_ticket_id"] == changed["ticket_id"]
    fresh = api.call("ticket.get", id=changed["ticket_id"])["ticket"]
    assert fresh["parent_id"] == ticket.id
    assert fresh["state"] == "queued" and fresh["phase"] == "work"


def test_language_setting_round_trip_through_api(api: Api) -> None:
    assert api.call("language.get")["language"] in ("es", "en")
    assert api.call("language.set", language="en") == {"language": "en"}
    assert api.call("language.get")["language"] == "en"
    assert api.call("language.set", language="es") == {"language": "es"}
    assert api.call("language.get")["language"] == "es"


def test_project_create_through_api(api: Api) -> None:
    created = api.call("project.create", location="~", folder="new-app", name="New App", checks=["true"])
    doc = created["doc"]
    repo = api.home / "new-app"
    assert Path(doc["repo"]) == repo.resolve() and doc["id"] == "new-app" and doc["checks"] == ["true"]
    assert (doc["mode"], doc["target_branch"]) == ("manual", "main")
    assert [p["doc"]["id"] for p in api.call("project.list")["projects"]] == ["new-app"]
    worktree = api.state / "integration" / "new-app"
    assert (worktree / ".git").is_file() and api.kicks == 1
    kind, data = api.error("project.create", location="~", folder="new-app", name="Again")
    assert kind == "REPO" and data["reason"] == "duplicate"


@pytest.mark.parametrize("existing", [False, True])
def test_project_create_failing_after_the_document_leaves_nothing(api: Api, existing: bool) -> None:
    repo = api.home / "new-app"
    if existing:
        repo.mkdir()
    foreign = api.state / "integration" / "new-app"
    foreign.mkdir(parents=True)
    (foreign / "theirs.txt").write_text("keep\n", encoding="utf-8")
    params = {"location": str(api.home), "folder": "new-app", "name": "New App"}

    kind, data = api.error("project.create", **params)
    assert kind == "REPO" and data["reason"] == "create_failed" and str(foreign) in data["detail"]
    assert [p.name for p in foreign.iterdir()] == ["theirs.txt"]
    assert (foreign / "theirs.txt").read_text(encoding="utf-8") == "keep\n"
    assert api.call("project.list")["projects"] == []
    assert not (api.config_dir / "removed" / "new-app").exists()
    assert repo.exists() is existing and (not existing or list(repo.iterdir()) == [])

    (foreign / "theirs.txt").unlink()
    foreign.rmdir()
    assert api.call("project.create", **params)["doc"]["id"] == "new-app"


@pytest.mark.parametrize("failing", ["adopt", "checkout"])
def test_project_create_failing_late_removes_its_worktree(
    api: Api, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(5, "Input/output error")

    params = {"location": str(api.home), "folder": "new-app", "name": "New App"}
    with monkeypatch.context() as patch:
        if failing == "adopt":
            patch.setattr(api.queue, "adopt", broken)
        else:       # the worktree is registered and its checkout fails
            patch.setattr(ProjectGit, "_reset_worktree_to_head", broken)
        kind, data = api.error("project.create", **params)
    assert kind == "REPO" and data["reason"] == "create_failed" and "Input/output" in data["detail"]
    assert not (api.home / "new-app").exists()
    assert not (api.state / "integration" / "new-app").exists()
    assert api.call("project.list")["projects"] == []
    assert api.call("project.create", **params)["doc"]["id"] == "new-app"
