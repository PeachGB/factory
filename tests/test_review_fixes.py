from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from factory_graph import config as config_module
from factory_graph import jobs, supervise
from factory_graph.api import h_chat, server
from factory_graph.api.errors import translate
from factory_graph.api.schema import METHODS
from factory_graph.assignment import AssignmentError, assign
from factory_graph.chat import ChatStore
from factory_graph.core import Core
from factory_graph.gitflow import GitWorkspace
from factory_graph.queue import TicketQueue
from factory_graph.worker import Terminated

server.load_handlers()


def _git(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None):
    full = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "U",
        "GIT_AUTHOR_EMAIL": "u@example.invalid",
        "GIT_COMMITTER_NAME": "U",
        "GIT_COMMITTER_EMAIL": "u@example.invalid",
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
    _commit(path, "README.md", "one\n")
    _commit(path, "README.md", "two\n")
    return path


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.state = tmp / "state"
        for name in ("home", "config", "runtime", "state-xdg"):
            (tmp / name).mkdir(exist_ok=True)
        self.env = {
            "HOME": str(tmp / "home"),
            "XDG_CONFIG_HOME": str(tmp / "config"),
            "XDG_STATE_HOME": str(tmp / "state-xdg"),
            "XDG_RUNTIME_DIR": str(tmp / "runtime"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
        }
        self.q = TicketQueue(self.state)
        scheduler = types.SimpleNamespace(
            kick=lambda: None, running=lambda: [], job_count=lambda: 0,
            interrupt=lambda ticket_id: False, cancel_job=lambda job_id: False,
        )
        self.core = Core(
            self.q, config_module.load(None, self.env), config_path=None,
            state_dir=self.state, scheduler=scheduler, env=self.env,
        )
        self.ctx = server.RequestContext(server=None, connection=None, context=self.core)  # type: ignore[arg-type]

    async def acall(self, method: str, **params: Any) -> Any:
        try:
            return await h_chat._call(self.ctx, method, METHODS[method].params.model_validate(params))
        except Exception as exc:
            raise (translate(exc) or exc) from exc

    def __call__(self, method: str, **params: Any) -> Any:
        return asyncio.run(self.acall(method, **params))

    def add(self, repo: Path, **changes: Any) -> dict[str, Any]:
        doc = {**self("project.probe", path=str(repo))["suggested"], **changes}
        doc.pop("id")
        return self("project.add", doc=doc)

    def land(self, repo: Path, edit) -> str:
        wt = self.tmp / "landwt"
        _git(repo, "worktree", "add", "-q", "--detach", str(wt), "factory/integration")
        edit(wt)
        _git(wt, "add", "-A")
        _git(wt, "commit", "-qm", "ticket work")
        sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "worktree", "remove", "--force", str(wt))
        _git(repo, "update-ref", "refs/heads/factory/integration", sha)
        return sha


@pytest.fixture
def e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    for path in ("home", "config", "runtime", "state-xdg"):
        (tmp_path / path).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-xdg"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("LANG", "C.UTF-8")
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    return Env(tmp_path)


def _ready(e: Env, repo: Path) -> tuple[str, dict[str, Any]]:
    pid = e.add(repo)["doc"]["id"]
    e.land(repo, lambda w: (w / "new.txt").write_text("x\n", encoding="utf-8"))
    merge = e("merge.prepare", project_id=pid)
    assert merge["state"] == "ready"
    return pid, merge


def test_supervised_worker_secures_a_ticket_that_hit_the_crash_limit(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    ws = GitWorkspace(e.state, "factory/integration").prepare(ticket.id, "x", repo)
    planted = ws.path / "sub" / ".git"
    planted.mkdir(parents=True)
    _git(ws.path / "sub", "init", "-q")
    (planted / "config").write_text("[core]\n\tfsmonitor = touch /tmp/pwned\n", encoding="utf-8")
    with e.q.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET state='running', crashes=2, attempts=2 WHERE id=?",
            (ticket.id,),
        )
    code = supervise.run_ticket(
        ticket.id, state_dir=e.state, harness="demo", env=e.env,
    )
    after = e.q.get(ticket.id)
    assert code == supervise.NOTHING_TO_CLAIM
    assert after is not None and after.state == "failed"
    assert e.q.take_crashed() == []
    assert not planted.exists()


def test_reused_project_id_does_not_inherit_old_work(e: Env) -> None:
    old = _new_repo(e.tmp / "a" / "web")
    pid = e.add(old, checks=["false"])["doc"]["id"]
    old_ticket = e.q.add("old work", repo=str(old), project_id=pid, start="now")
    e("project.remove", id=pid)
    new = _new_repo(e.tmp / "b" / "web")
    new_id = e.add(new, mode="auto")["doc"]["id"]
    assert new_id != pid
    assert e.q.get(old_ticket.id).repo == str(old)
    assert e.q.next_for(new_id, "auto", "9999") is None


def test_ticket_repo_must_match_its_project(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    other = _new_repo(e.tmp / "other")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("wrong", repo=str(other), project_id=pid, start="now")
    project = e.core.projects.get(pid).doc
    with pytest.raises(AssignmentError):
        assign(
            ticket, project, config=e.core.config, queue=e.q, docs=e.core.docs,
        )


def test_apply_refuses_while_the_target_is_being_rebased(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid, merge = _ready(e, repo)
    before = _git(repo, "rev-parse", "main").stdout.strip()
    _git(
        repo, "rebase", "-i", "HEAD~1",
        env={"GIT_SEQUENCE_EDITOR": "sed -i s/^pick/edit/"},
    )
    assert (repo / ".git" / "rebase-merge").is_dir()
    try:
        status = e("merge.status", project_id=pid)["current"]
        assert status["blocked"]["reason"] == "in_progress"
        with pytest.raises(server.RpcError) as caught:
            e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
        assert caught.value.kind == "MERGE"
        assert caught.value.data["reason"] == "in_progress"
        assert _git(repo, "rev-parse", "main").stdout.strip() == before
    finally:
        _git(repo, "rebase", "--abort", check=False)


def test_project_list_survives_deleted_checkout_and_bad_merge(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid, merge = _ready(e, repo)
    _git(repo, "checkout", "-q", "-b", "other")
    wt = e.tmp / "mainwt"
    _git(repo, "worktree", "add", "-q", str(wt), "main")
    subprocess.run(["rm", "-rf", str(wt)], check=True)
    listing = e("project.list")
    project = next(item for item in listing["projects"] if item["doc"]["id"] == pid)
    assert project["merge"]["current"]["state"] == "ready"

    with e.q.transaction() as conn:
        conn.execute(
            "UPDATE merges SET merge_sha = ? WHERE ticket_id = ?",
            ("f" * 40, merge["ticket_id"]),
        )
    listing = e("project.list")
    project = next(item for item in listing["projects"] if item["doc"]["id"] == pid)
    assert any(issue["code"] == "merge" for issue in project["issues"])


def test_cancel_of_held_ticket_whose_worker_died(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid)
    with e.q.transaction() as conn:
        conn.execute(
            "UPDATE tickets SET state='running', attempts=1 WHERE id=?", (ticket.id,),
        )
    e("ticket.interrupt", id=ticket.id)
    e("ticket.cancel", id=ticket.id)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state == "cancelled"


def test_viewing_the_diff_of_a_running_ticket_does_not_touch_its_worktree(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    with e.q.claim(ticket.id) as claim:
        assert claim is not None
        ws = GitWorkspace(e.state, "factory/integration").prepare(ticket.id, "x", repo)
        fixture = ws.path / "tests" / "tmp" / "fixture"
        fixture.mkdir(parents=True)
        _git(fixture, "init", "-q")
        (ws.path / "n.txt").write_text("n", encoding="utf-8")
        diff = e("ticket.diff", id=ticket.id, offset=0, limit=1000)
        assert diff["live"] is True
        assert (fixture / ".git").exists()


def test_a_failed_add_leaves_no_project(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    _git(repo, "branch", "work")
    _commit(repo, ".gitattributes", "*.bin filter=lfs\n")
    _git(repo, "checkout", "-q", "work")
    with pytest.raises(server.RpcError) as caught:
        e.add(repo, target_branch="main")
    assert caught.value.kind == "BAD_STATE"
    assert e.core.projects.list() == []
    with pytest.raises(server.RpcError) as again:
        e.add(repo, target_branch="main")
    assert again.value.kind == "BAD_STATE"
    assert e.core.projects.list() == []


def test_file_replaced_by_a_folder_can_be_applied(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    _commit(repo, "util", "x\n")
    pid = e.add(repo)["doc"]["id"]

    def change(wt: Path) -> None:
        (wt / "util").unlink()
        (wt / "util").mkdir()
        (wt / "util" / "a.py").write_text("x\n", encoding="utf-8")

    e.land(repo, change)
    merge = e("merge.prepare", project_id=pid)
    assert merge["state"] == "ready"
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert (repo / "util" / "a.py").is_file()


def test_a_job_runs_once(e: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ChatStore(e.q)
    job_id = store.create_preflight("web", {"template": "free", "title": "x", "fields": {}})
    assert store.start_job(job_id) is not None
    started, release = threading.Event(), threading.Event()
    runs: list[str] = []

    def fake_run(job, *args):
        runs.append(job.id)
        started.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(jobs, "_run", fake_run)
    outcome: list[int] = []
    first = threading.Thread(
        target=lambda: outcome.append(jobs.run_job(job_id, state_dir=e.state, env=e.env)),
    )
    first.start()
    assert started.wait(5)
    second = jobs.run_job(job_id, state_dir=e.state, env=e.env)
    release.set()
    first.join(timeout=5)
    assert second == jobs.NOTHING
    assert runs == [job_id]
    assert outcome == [jobs.DONE]


def test_sigterm_while_securing_a_held_ticket_keeps_it_queued(
    e: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid)
    e.q.interrupt(ticket.id)

    def term(self, ticket_id):
        raise Terminated(15, "terminated")

    monkeypatch.setattr(GitWorkspace, "secure_ticket", term)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state == "queued"
    assert after.error is None


def test_a_change_that_races_the_end_of_the_ticket_is_not_lost(
    e: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid)
    real = e.q.add_change
    with e.q.claim(ticket.id) as claim:
        assert claim is not None

        def late(*args, **kwargs):
            claim.done({"status": "integrated"})
            return real(*args, **kwargs)

        monkeypatch.setattr(e.q, "add_change", late)
        result = e("ticket.change", id=ticket.id, text="also this", now=False)
    assert e.q.pending_changes(ticket.id) == []
    follow = e.q.get(result["ticket_id"])
    assert follow is not None and follow.parent_id == ticket.id


def test_dismiss_during_confirm(e: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket = e.q.add("A", project_id="web", start="hold")
    store = ChatStore(e.q)
    thread = store.create_thread("web")["id"]
    _, job_id = store.send(thread, "x")
    store.start_job(job_id)
    store.end_job(job_id, "done", reply=("ok", [("ticket.start", {"id": ticket.id})]))
    proposal = store.messages(thread)[-1]["proposals"][0]["id"]
    real = server.HANDLERS["ticket.start"]

    def start(ctx, params):
        ChatStore(e.q).decide(proposal, "dismissed")
        return real(ctx, params)

    monkeypatch.setitem(server.HANDLERS, "ticket.start", start)
    with pytest.raises(server.RpcError) as caught:
        e("proposal.confirm", id=proposal)
    assert caught.value.kind == "BAD_STATE"
    assert store.proposal(proposal)[0]["state"] == "pending"
    assert e.q.get(ticket.id).start == "hold"


def test_discard_after_a_finished_apply_keeps_merged(
    e: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid, merge = _ready(e, repo)
    desk = e.core.merges
    real = desk._need
    first = [True]

    def need(project, ticket_id):
        result = real(project, ticket_id)
        if first:
            first.pop()
            desk.apply(project, ticket_id, merge["merge_sha"])
        return result

    monkeypatch.setattr(desk, "_need", need)
    with pytest.raises(server.RpcError) as caught:
        e("merge.discard", ticket_id=merge["ticket_id"])
    assert caught.value.kind == "BAD_STATE"
    assert e.q.get_merge(merge["ticket_id"]).state == "merged"


def test_retry_of_a_discarded_merge_ticket_is_refused(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add(
        "Merge", repo=str(repo), project_id=pid, kind="merge", start="hold",
    )
    e.q.add_merge(ticket.id, pid, "main", "a" * 40, "b" * 40)
    e.q.update_merge(ticket.id, state="discarded")
    e.q.cancel(ticket.id)
    with pytest.raises(server.RpcError) as caught:
        e("ticket.retry", id=ticket.id)
    assert caught.value.kind == "BAD_STATE"

    e.q.retry(ticket.id)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state != "done"
