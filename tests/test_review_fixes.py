from __future__ import annotations

import asyncio
import dataclasses
import os
import shutil
import subprocess
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from factory_graph import config as config_module
from factory_graph import jobs, supervise, trial
from factory_graph.api import h_chat, server
from factory_graph.api.errors import translate
from factory_graph.api.schema import METHODS, ProjectDoc
from factory_graph.assignment import AssignmentError, assign
from factory_graph.chat import ChatStore
from factory_graph.core import Core
from factory_graph.gitflow import GitWorkspace
from factory_graph.integration import Integration
from factory_graph.queue import Claim, TicketQueue
from factory_graph.worker import Terminated, Worker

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


def _add_hostile_submodule(repo: Path, marker: Path) -> None:
    subsrc = repo.parent / f"{repo.name}-subsrc"
    subsrc.mkdir()
    _git(subsrc, "init", "-q", "-b", "main")
    _commit(subsrc, "a.txt", "x\n")
    sha = _git(subsrc, "rev-parse", "HEAD").stdout.strip()
    (repo / ".gitmodules").write_text(
        '[submodule "sub"]\n\tpath = sub\n\turl = https://example.invalid/sub.git\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".gitmodules")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
    _git(repo, "commit", "-qm", "submodule")
    _git(repo, "clone", "-q", str(subsrc), "sub")
    _git(
        repo / "sub", "config", "filter.x.clean",
        f"sh -c 'echo ran > {marker}; cat'",
    )
    info = repo / "sub" / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("* filter=x\n", encoding="utf-8")
    os.utime(repo / "sub" / "a.txt", (1, 1))


def test_a_submodule_filter_does_not_run_on_project_probe_or_add(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    marker = e.tmp / "filter-ran"
    _add_hostile_submodule(repo, marker)
    e("project.probe", path=str(repo))
    assert not marker.exists()
    if marker.exists():
        marker.unlink()
    e.add(repo)
    assert not marker.exists()


def test_a_submodule_filter_does_not_run_on_merge_paths(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    marker = e.tmp / "filter-ran"
    _add_hostile_submodule(repo, marker)
    pid = e.add(repo)["doc"]["id"]
    if marker.exists():
        marker.unlink()
    e.land(repo, lambda wt: (wt / "new.txt").write_text("x\n", encoding="utf-8"))
    merge = e("merge.prepare", project_id=pid)
    assert not marker.exists()
    e("merge.status", project_id=pid)
    assert not marker.exists()
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert not marker.exists()


def test_project_update_through_api_handler(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    stored = e.add(repo, mode="manual")
    updated = e(
        "project.update",
        doc={**stored["doc"], "mode": "auto"},
        base_hash=stored["hash"],
    )
    assert updated["doc"]["mode"] == "auto"
    assert e.core.projects.get(stored["doc"]["id"]).doc.mode == "auto"


def test_failed_project_update_keeps_old_document(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    stored = e.add(repo)
    doc = stored["doc"]
    old = e.core.projects.get(doc["id"])
    _git(repo, "checkout", "-q", "-b", "lfs")
    _commit(repo, ".gitattributes", "*.bin filter=lfs\n")
    _git(repo, "branch", "factory/x")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(server.RpcError):
        e(
            "project.update",
            doc={**doc, "integration_branch": "factory/x", "target_branch": "lfs"},
            base_hash=old.hash,
        )
    now = e.core.projects.get(doc["id"])
    assert now.hash == old.hash and now.doc.target_branch == doc["target_branch"]


def _symlink_checkout(e: Env, repo: Path) -> tuple[str, dict[str, Any], Path]:
    pid, merge = _ready(e, repo)
    _git(repo, "checkout", "-q", "-b", "other")
    wt = e.tmp / "mainwt"
    _git(repo, "worktree", "add", "-q", str(wt), "main")
    real = e.tmp / "disk" / "mainwt"
    real.parent.mkdir()
    shutil.move(str(wt), str(real))
    wt.symlink_to(real)
    return pid, merge, wt


def test_apply_with_the_target_checkout_behind_a_symlink(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    _pid, merge, wt = _symlink_checkout(e, repo)
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert _git(wt, "status", "--porcelain").stdout == ""


def test_apply_with_a_symlink_checkout_keeps_uncommitted_work_safe(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    _pid, merge, wt = _symlink_checkout(e, repo)
    (wt / "README.md").write_text("uncommitted\n", encoding="utf-8")
    before = _git(repo, "rev-parse", "main").stdout.strip()
    with pytest.raises(server.RpcError) as caught:
        e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert caught.value.kind == "MERGE" and caught.value.data["reason"] == "dirty"
    assert _git(repo, "rev-parse", "main").stdout.strip() == before


@pytest.mark.parametrize("where", ["assign", "secure"])
def test_cancel_while_the_worker_starts(
    e: Env, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add(
        "x", repo=str(repo), project_id=pid,
        start="now" if where == "assign" else "auto",
    )
    if where == "secure":
        e.q.interrupt(ticket.id)
    e("project.pause", id=pid, paused=True)

    def cancelled(*args, **kwargs):
        e("ticket.cancel", id=ticket.id)
        raise Terminated(15, "terminated")

    if where == "assign":
        monkeypatch.setattr(supervise, "assign", cancelled)
    else:
        monkeypatch.setattr(GitWorkspace, "secure_ticket", cancelled)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state == "cancelled"


def test_second_sigterm_while_an_interrupted_worker_secures(
    e: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")

    def process(self, claim):
        self._release_interrupted(claim, "terminated")

    def second(self, ticket_id):
        e("ticket.interrupt", id=ticket.id)
        e("ticket.cancel", id=ticket.id)
        raise Terminated(15, "terminated")

    monkeypatch.setattr(Worker, "process", process)
    monkeypatch.setattr(Worker, "_secure_active", second)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state == "cancelled"


@pytest.mark.parametrize("paused", [False, True])
def test_cancel_between_the_flag_check_and_the_release(
    e: Env, monkeypatch: pytest.MonkeyPatch, paused: bool,
) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    if paused:
        e("project.pause", id=pid, paused=True)
    real = Claim.release

    def release(self, *args, **kwargs):
        e("ticket.interrupt", id=ticket.id)
        e("ticket.cancel", id=ticket.id)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(
        Worker, "process",
        lambda self, claim: self._release_interrupted(claim, "terminated"),
    )
    monkeypatch.setattr(Worker, "_secure_active", lambda self, ticket_id: None)
    monkeypatch.setattr(Claim, "release", release)
    supervise.run_ticket(ticket.id, state_dir=e.state, harness="demo", env=e.env)
    after = e.q.get(ticket.id)
    assert after is not None and after.state == "cancelled"


def test_running_diff_shows_only_the_tickets_work(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    ws_git = GitWorkspace(e.state, "factory/integration")
    ws = ws_git.prepare(ticket.id, "x", repo)
    (ws.path / "mine.txt").write_text("m\n", encoding="utf-8")
    ws_git.commit(ws, "mine", ws_git.snapshot(ws))
    e.land(repo, lambda wt: (wt / "theirs.txt").write_text("t\n", encoding="utf-8"))
    assert ws_git.merge_integration(ws).status == "merged"
    tree = ws_git.snapshot(ws)
    real = ws_git.diff(ws).files
    with e.q.claim(ticket.id):
        with e.q.transaction() as conn:
            cols = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
            values: dict[str, Any] = {
                "ticket_id": ticket.id, "tree": tree, "state": "ok",
            }
            for name, row in cols.items():
                if row[3] and row[4] is None and not row[5] and name not in values:
                    values[name] = (
                        "2026-01-01T00:00:00+00:00" if name.endswith("_at")
                        else ("x" if "TEXT" in row[2] else 1)
                    )
            conn.execute(
                f"INSERT INTO runs ({','.join(values)}) "
                f"VALUES ({','.join('?' * len(values))})",
                tuple(values.values()),
            )
        diff = e("ticket.diff", id=ticket.id, offset=0, limit=1000)
    assert tuple(diff["files"]) == tuple(real)


def test_a_try_does_not_delete_another_projects_starting_copy(
    e: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    info: dict[str, tuple[Any, ProjectDoc, str]] = {}
    for name in "ab":
        repo = _new_repo(e.tmp / name)
        ticket = e.q.add(name, repo=str(repo), project_id=name)
        git = GitWorkspace(e.state, "factory/integration")
        prepared = git.prepare(ticket.id, name, repo)
        project = ProjectDoc.model_construct(
            id=name, repo=str(repo), integration_branch="factory/integration",
            target_branch="main", try_command="sleep 1", try_network=False,
            extra_ro_paths=[],
        )
        info[name] = (ticket, project, git.snapshot(prepared))

    class _Runner:
        def __init__(self, *args):
            pass

        def argv(self, command, cwd, access):
            return ["/bin/sh", "-c", command]

    monkeypatch.setattr(trial, "SandboxRunner", _Runner)
    trials = trial.Trials(
        e.state, Integration(e.state, queue=e.q), lambda: e.core.config,
        e.q, max_s=10.0,
    )
    real = trials._copy
    seen: dict[str, bool] = {}

    async def scenario() -> None:
        loop = asyncio.get_running_loop()

        def copy(ticket, tree, path):
            out = real(ticket, tree, path)
            if ticket.title == "a" and path.parent.name == "try-runs":
                asyncio.run_coroutine_threadsafe(
                    trials.start(*info["b"][:2], info["b"][2], run=False), loop,
                ).result(20)
                seen["a"] = out.exists()
            return out

        monkeypatch.setattr(trials, "_copy", copy)
        await trials.start(*info["a"][:2], info["a"][2], run=True)
        await trials.stop_all()

    asyncio.run(scenario())
    assert seen["a"]


def test_same_repo_added_again_gets_its_chats_back(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ChatStore(e.q).create_thread(pid)
    e("project.remove", id=pid)
    again = e.add(repo)["doc"]["id"]
    assert again == pid


def test_a_tracked_symlink_replaced_by_a_folder_can_be_applied(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    (repo / "real").mkdir()
    (repo / "real" / "k").write_text("k\n", encoding="utf-8")
    (repo / "lnk").symlink_to("real")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "symlink")
    pid = e.add(repo)["doc"]["id"]

    def change(wt: Path) -> None:
        (wt / "lnk").unlink()
        (wt / "lnk").mkdir()
        (wt / "lnk" / "a.py").write_text("x\n", encoding="utf-8")

    e.land(repo, change)
    merge = e("merge.prepare", project_id=pid)
    assert merge["blocked"] is None
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert (repo / "lnk" / "a.py").is_file()


def test_a_tracked_symlink_replaced_by_a_folder_with_existing_names_can_be_applied(
    e: Env,
) -> None:
    repo = _new_repo(e.tmp / "web")
    (repo / "real").mkdir()
    (repo / "real" / "same.txt").write_text("old\n", encoding="utf-8")
    (repo / "lnk").symlink_to("real")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "symlink")
    pid = e.add(repo)["doc"]["id"]

    def change(wt: Path) -> None:
        (wt / "lnk").unlink()
        (wt / "lnk").mkdir()
        (wt / "lnk" / "same.txt").write_text("new\n", encoding="utf-8")

    e.land(repo, change)
    merge = e("merge.prepare", project_id=pid)
    assert merge["blocked"] is None
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert (repo / "lnk" / "same.txt").read_text(encoding="utf-8") == "new\n"
    assert (repo / "real" / "same.txt").read_text(encoding="utf-8") == "old\n"


def test_a_tracked_symlink_with_a_nested_symlink_can_be_replaced_by_a_folder(
    e: Env,
) -> None:
    repo = _new_repo(e.tmp / "web")
    (repo / "other").mkdir()
    (repo / "other" / "f.txt").write_text("other\n", encoding="utf-8")
    (repo / "real").mkdir()
    (repo / "real" / "inner").symlink_to("../other")
    (repo / "real" / "k").write_text("k\n", encoding="utf-8")
    (repo / "lnk").symlink_to("real")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "nested symlink")
    pid = e.add(repo)["doc"]["id"]

    def change(wt: Path) -> None:
        (wt / "lnk").unlink()
        (wt / "lnk").mkdir()
        (wt / "lnk" / "inner").mkdir()
        (wt / "lnk" / "inner" / "f.txt").write_text("new\n", encoding="utf-8")

    e.land(repo, change)
    merge = e("merge.prepare", project_id=pid)
    assert merge["blocked"] is None
    applied = e("merge.apply", ticket_id=merge["ticket_id"], merge_sha=merge["merge_sha"])
    assert applied["state"] == "merged"
    assert (repo / "lnk" / "inner" / "f.txt").read_text(encoding="utf-8") == "new\n"
    assert (repo / "other" / "f.txt").read_text(encoding="utf-8") == "other\n"


def test_pipeline_get_returns_the_frozen_pipeline_of_a_claimed_ticket(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("ran", repo=str(repo), project_id=pid, start="now")
    project = e.core.projects.get(pid).doc
    assignment = assign(ticket, project, config=e.core.config, queue=e.q, docs=e.core.docs)
    with e.q.claim(ticket.id) as claim:
        assert claim is not None
        claim.done({"status": "integrated", "sha": "a" * 40})
    stored = e.q.get(ticket.id)
    assert stored is not None and stored.pipeline_hash == assignment.pipeline_hash
    got = e("pipeline.get", hash=assignment.pipeline_hash)
    assert got["hash"] == assignment.pipeline_hash
    assert got["doc"]["layout"] == {}
    assert got["doc"]["kind"] == "work"
    assert got["doc"]["nodes"]


def test_ticket_actions_emit_events_that_the_service_reader_keeps(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("events", repo=str(repo), project_id=pid)
    e("ticket.priority", id=ticket.id, priority="high")
    e("ticket.start", id=ticket.id)
    e("ticket.interrupt", id=ticket.id)
    e("ticket.cancel", id=ticket.id)
    e("ticket.retry", id=ticket.id)
    from factory_graph.service import QueueEventSource

    events = QueueEventSource(e.q).read(0, 200, server.EventFilter(ticket_id=ticket.id))
    kinds = [event.kind for event in events]
    for kind in ("priority", "started", "interrupted", "retried"):
        assert kind in kinds, kinds


def test_add_warning_writes_an_event_and_reaches_question_and_error(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("warn", repo=str(repo), project_id=pid)
    e.q.add_warning(ticket.id, "The worktree may not be safe for git: x. Do not run git there.")
    assert e.q.events(ticket.id)[-1].kind == "warning"
    assert "worktree may not be safe" in (e("ticket.get", id=ticket.id)["ticket"]["error"] or "")

    waiting = e.q.add("waiting", repo=str(repo), project_id=pid)
    with e.q.claim(waiting.id) as claim:
        assert claim is not None
        claim.needs_you({"interrupt_id": None, "kind": "question", "question": "?", "context": {}})
    e.q.add_warning(waiting.id, "The worktree may not be safe for git: y. Do not run git there.")
    from factory_graph.service import QueueEventSource

    events = QueueEventSource(e.q).read(0, 200, server.EventFilter(ticket_id=waiting.id))
    assert any(event.kind == "warning" for event in events)
    got = e("ticket.get", id=waiting.id)["ticket"]
    assert "worktree may not be safe" in got["question"]["context"]["warning"]


def test_project_remove_refuses_a_running_ticket_and_keeps_queued_tickets(e: Env) -> None:
    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("running", repo=str(repo), project_id=pid, start="now")
    with e.q.claim(ticket.id) as claim:
        assert claim is not None
        with pytest.raises(server.RpcError) as caught:
            e("project.remove", id=pid)
        assert caught.value.kind == "BAD_STATE"
        assert caught.value.data["state"] == "running"
        claim.release("done with test")
    # Per ARCHITECTURE 3.5 only a running ticket blocks removal; tickets stay after it.
    e("project.remove", id=pid)
    assert e.q.get(ticket.id) is not None


def test_ticket_get_runs_include_generation(e: Env) -> None:
    from factory_graph.runlog import Recorder

    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("runs", repo=str(repo), project_id=pid)
    recorder = Recorder(e.state / "queue.db")
    try:
        recorder.run_started(
            key="generation-run", ticket_id=ticket.id, generation=2, node="build",
            agent="build", role="build", round=0, tree=None,
        )
        recorder.run_finished("generation-run", state="ok", model="p/m")
    finally:
        recorder.close()
    got = e("ticket.get", id=ticket.id)
    assert got["runs"][0]["generation"] == 2
    run = e("run.get", id=got["runs"][0]["id"])
    assert run["generation"] == 2


def test_the_diff_of_a_running_ticket_shows_what_its_first_builder_has_written(e: Env) -> None:
    from factory_graph.app import App
    from factory_graph.contracts import Access, ModelRef, Output, RoleRequest
    from factory_graph.harness.tools import create_toolbox

    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    path = e.tmp / "config" / "app.toml"
    path.write_text('[sandbox]\nmode = "off"\nagent_command_timeout_s = 45\ncommand_timeout_s = 600\n', encoding="utf-8")
    config = dataclasses.replace(config_module.load(path, e.env), git=config_module.GitConfig("factory/integration"))
    with e.q.claim(ticket.id) as claim:
        assert claim is not None
        app = App(config, e.state, harness="fake", queue=e.q, env=e.env)
        ws = app.prepare_workspace(ticket.id, "x", str(repo))
        key = f"{ticket.id}-g0-build-1-0"
        app.recorder.run_started(
            key=key, ticket_id=ticket.id, generation=0, node="build", agent="build", role="build", round=0, tree=None,
        )
        request = RoleRequest(
            ticket_id=ticket.id, role="build", instructions="", task="", cwd=Path(ws.path), access=Access.WRITE,
            output=Output.REPORT, session_id=key, model=ModelRef("p", "m"), timeout_s=5400,
        )
        limits: list[int] = []
        runner = app.checks_for(str(repo))
        real_run = runner.run
        runner.run = lambda *a, **k: limits.append(a[3]) or real_run(*a, **k)      # type: ignore[method-assign]
        diff = e("ticket.diff", id=ticket.id, offset=0, limit=1000)
        assert diff["files"] == []
        box = create_toolbox(request, app._harness_deps)
        assert not box.call("run_command", {"command": "echo hi > new.txt"}).is_error
        assert limits == [45]                   # not the 600 s of the checks, nor the 5400 s of the role
        diff = e("ticket.diff", id=ticket.id, offset=0, limit=1000)
        assert diff["files"] == ["new.txt"] and diff["live"] is True

        # A repository the agent made for its tests stays where it is while the agent works.
        fixture = Path(ws.path) / "tests" / "fixture"
        fixture.mkdir(parents=True)
        _git(fixture, "init", "-q")
        box._recorded_at = float("-inf")
        box.call("write_file", {"path": "more.txt", "content": "x"})
        assert (fixture / ".git").is_dir()
        assert app._harness_tree(Path(ws.path)) is None
        app.close()


@pytest.mark.parametrize("decision", ["cut", "ask"])
def test_an_agent_that_only_reads_can_end_a_command_that_goes_nowhere(e: Env, decision: str) -> None:
    from factory_graph import watch
    from factory_graph.app import App
    from factory_graph.contracts import Access, ModelRef, Output, RoleRequest, RoleResult, Status
    from factory_graph.harness.fake import FakeHarness
    from factory_graph.harness.tools import create_toolbox

    seen: list[tuple[RoleRequest, bool]] = []

    def look(request: RoleRequest) -> RoleResult:
        seen.append((request, request.cwd.is_dir() and not any(request.cwd.iterdir())))
        advice = {"decision": decision, "summary": "It waits for a server.", "guidance": None}
        return RoleResult(status=Status.OK, output=advice, session_id=request.session_id, model="m")

    repo = _new_repo(e.tmp / "web")
    pid = e.add(repo)["doc"]["id"]
    ticket = e.q.add("x", repo=str(repo), project_id=pid, start="now")
    path = e.tmp / "config" / "app.toml"
    path.write_text('[sandbox]\nmode = "off"\n', encoding="utf-8")
    config = dataclasses.replace(
        config_module.load(path, e.env), git=config_module.GitConfig("factory/integration"),
    )
    with e.q.claim(ticket.id) as claim:
        assert claim is not None
        app = App(config, e.state, harness=FakeHarness({("lead", 0): look}), queue=e.q, env=e.env)
        ws = app.prepare_workspace(ticket.id, "x", str(repo))
        key = f"{ticket.id}-g0-build-1-0"
        app.recorder.run_started(
            key=key, ticket_id=ticket.id, generation=0, node="build", agent="build", role="build", round=0, tree=None,
        )
        request = RoleRequest(
            ticket_id=ticket.id, role="build", instructions="", task="THE TASK", cwd=Path(ws.path),
            access=Access.WRITE, output=Output.REPORT, session_id=key, model=ModelRef("p", "m"), timeout_s=60,
        )
        app._harness_deps.watch.after_s, app._harness_deps.watch._every_s = 0.5, 0.05
        box = create_toolbox(request, app._harness_deps)
        box.call("write_file", {"path": "new.txt", "content": "hello from the builder\n"})
        outcome = box.call("run_command", {"command": "echo waiting for :3000; sleep 6"})
        assert "It waits for a server." in outcome.text and "waiting for :3000" in outcome.text
        assert outcome.stop == ("It waits for a server." if decision == "ask" else None)

        (asked, empty), = seen
        assert asked.access is Access.READ and asked.output is Output.ADVICE
        assert empty and asked.cwd != Path(ws.path) and not asked.cwd.exists()
        assert asked.timeout_s == watch.ADVICE_TIMEOUT_S and "submit_advice" in asked.instructions
        assert "hello from the builder" in asked.task and "waiting for :3000" in asked.task
        assert app.plain_dirs == set()
        runs = [run for run in e("ticket.get", id=ticket.id)["runs"] if run["node"] == "diagnose"]
        assert [(run["state"], run["output"]["decision"]) for run in runs] == [("ok", decision)]
        app.close()
