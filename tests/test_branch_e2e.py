"""Branch merges end to end: the real service over its socket, the demo harness, real git (package 8).

The scenarios are paired into two tests so the whole file stays under 90 seconds: the service runs two
workers at a time, and each test keeps a second project busy beside the one it is watching. Every
scenario still has its own repository, project and assertions.

The demo resolver rewrites ``demo/<slug>.md`` — the slug of the ticket title — so a conflict in exactly
that file is resolved by the harness, and a conflict where both sides carry the harness's own
``<!-- demo-round -->`` marker makes its edit refuse ("old text is not unique"): that is how the
harness is made to fail on purpose here.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from factory_graph.api.client import RpcClient
from factory_graph.api.server import RpcError

DELAY_MS = "5"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", f"Edit {name}")
    return _sha(repo, "HEAD")


def _branch(repo: Path, name: str, filename: str, text: str) -> str:
    _git(repo, "checkout", "-q", "-b", name, "main")
    sha = _commit(repo, filename, text)
    _git(repo, "checkout", "-q", "main")
    return sha


def _sha(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", ref).stdout.strip()


def _refs(repo: Path, *names: str) -> str:
    """The named refs, name and sha, exactly as git prints them."""
    return _git(
        repo, "for-each-ref", "--format=%(refname) %(objectname)",
        *[f"refs/heads/{name}" for name in names],
    ).stdout


def _try_read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _git_child(pid: int, subcommand: str) -> bool:
    """Whether the process is running a `git <subcommand>` child right now. Every child of a worker is
    spawned through proc.py, so it is a direct child whose argv says what it is; `git commit` only
    ever runs in the commit node."""
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return False
    for task in tasks:
        try:
            children = Path(f"/proc/{pid}/task/{task}/children").read_text().split()
        except OSError:
            continue
        for child in children:
            try:
                argv = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if subcommand.encode() in argv:
                return True
    return False


def _merge_commits(repo: Path, base: str, head: str) -> list[list[str]]:
    """The merge commits of the result, newest first, as [sha, parent1, parent2]."""
    return [
        line.split() for line in
        _git(repo, "rev-list", "--first-parent", "--parents", f"{base}..{head}").stdout.splitlines()
        if len(line.split()) == 3
    ]


def _remote_trap(repo: Path, marker: Path) -> None:
    """A remote that touches a file the moment anything contacts it."""
    _git(repo, "config", "protocol.ext.allow", "always")
    _git(repo, "remote", "add", "origin", f"ext::sh -c touch% {marker}")


class Running:
    """One ``factory-graph serve`` in temporary XDG folders, and the calls the app makes."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.state = tmp / "state"
        self.socket = tmp / "run" / "api.sock"
        self.log = tmp / "service.log"
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(tmp / "home"), "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(tmp / "config"), "XDG_STATE_HOME": str(tmp / "state-xdg"),
            "XDG_RUNTIME_DIR": str(tmp / "run"), "FACTORY_GRAPH_DEMO_DELAY_MS": DELAY_MS,
        }
        for name in ("home", "config", "state-xdg"):
            (tmp / name).mkdir(exist_ok=True)
        (tmp / "run").mkdir(mode=0o700, exist_ok=True)
        self.proc: subprocess.Popen[bytes] | None = None
        self.client: RpcClient | None = None

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "factory_graph.cli", "--state-dir", str(self.state),
                 "--harness", "demo", "serve", "--socket", str(self.socket)],
                env=self.env, stdout=log, stderr=log,
            )
        self.until(self.socket.exists, "the socket", timeout=30)
        self.client = RpcClient(self.socket, timeout=120).connect()

    def stop(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                assert self.proc.wait(20) == 0
            except (subprocess.TimeoutExpired, AssertionError):
                self.proc.kill()
                self.proc.wait(5)
                raise AssertionError(f"service did not stop: {self.log.read_text()[-2000:]}")

    def __call__(self, method: str, **params: Any) -> Any:
        assert self.client is not None
        return self.client.call(method, params)

    def error(self, method: str, **params: Any) -> tuple[str, dict[str, Any]]:
        with pytest.raises(RpcError) as caught:
            self(method, **params)
        return caught.value.kind, caught.value.data

    def until(self, ready: Callable[[], Any], what: str, timeout: float = 60) -> Any:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            found = ready()
            if found:
                return found
            assert self.proc is not None and self.proc.poll() is None, self.log.read_text()[-3000:]
            time.sleep(0.04)
        raise AssertionError(f"waited too long for {what}\n{self.log.read_text()[-3000:]}")

    def project(self, repo: Path, **changes: Any) -> str:
        doc = {**self("project.probe", path=str(repo))["suggested"], "mode": "auto", **changes}
        doc.pop("id")
        return self("project.add", doc=doc)["doc"]["id"]

    def worker_of(self, ticket_id: str) -> int | None:
        for entry in self("system.status")["workers"]:
            if entry["ticket_id"] == ticket_id:
                return int(entry["pid"])
        return None

    def merge_done(self, ticket_id: str) -> dict[str, Any]:
        """The ticket once the worker has ended it, in any of the end states."""
        def ended() -> dict[str, Any] | None:
            ticket = self("ticket.get", id=ticket_id)["ticket"]
            return ticket if ticket["state"] in ("done", "needs_you", "failed", "cancelled") else None
        return self.until(ended, f"{ticket_id} to end")


@pytest.fixture(scope="module")
def running(tmp_path_factory: pytest.TempPathFactory) -> Running:
    service = Running(tmp_path_factory.mktemp("branch-e2e"))
    service.start()
    try:
        yield service
    finally:
        service.stop()


def _create(running: Running, project_id: str, target: tuple[str, str], sources: list[tuple[str, str]],
            key: str) -> dict[str, Any]:
    return running(
        "branch_merge.create", project_id=project_id,
        target={"name": target[0], "sha": target[1]},
        sources=[{"name": name, "sha": sha} for name, sha in sources],
        client_key=key,
    )


def test_two_branches_reach_the_accept_while_a_worker_is_killed_midway(
    running: Running, tmp_path: Path,
) -> None:
    # Two things at once: a clean branch and a conflicting one, from create to the user's accept, and
    # a second project whose worker is SIGKILLed while it merges and again while it commits.
    repo = tmp_path / "web"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "README.md", "# Web\n")
    marker = tmp_path / "remote-touched"
    _remote_trap(repo, marker)
    # The conflicted file is the one the demo resolver rewrites: demo/<slug of the title>.md.
    limpia = _branch(repo, "limpia", "nuevo.txt", "nuevo\n")
    conflicto = _branch(repo, "conflicto", "demo/merge-de-2-ramas-en-main.md", "de la rama\n")
    main_sha = _commit(repo, "demo/merge-de-2-ramas-en-main.md", "del destino\n")
    pid = running.project(repo, checks=["test -f README.md"])
    before = _refs(repo, "limpia", "conflicto")
    accept = _create(running, pid, ("main", main_sha), [("limpia", limpia), ("conflicto", conflicto)], "ok")
    accept_id = accept["ticket_id"]
    assert accept["state"] == "preparing" and accept["ticket_state"] in ("queued", "running")
    assert running("ticket.get", id=accept_id)["ticket"]["title"] == "Merge de 2 ramas en main"

    # The second project, whose worker will be killed: created while the first one is running.
    kill_repo = tmp_path / "killme"
    kill_repo.mkdir()
    _git(kill_repo, "init", "-q", "-b", "main")
    base = _commit(kill_repo, "README.md", "# Kill\n")
    alpha = _branch(kill_repo, "alpha", "alpha.txt", "alpha\n")
    kill_pid = running.project(kill_repo)
    kill_before = _refs(kill_repo, "alpha")
    kill_id = _create(running, kill_pid, ("main", base), [("alpha", alpha)], "kill")["ticket_id"]
    first = running.until(lambda: running.worker_of(kill_id), "the worker to kill")

    # Killed while it merges: MERGE_HEAD says a merge is pending and no commit has landed yet.
    merge_head = kill_repo / ".git" / "worktrees" / kill_id / "MERGE_HEAD"
    end = time.monotonic() + 75
    while time.monotonic() < end:
        if _try_read(merge_head) == alpha:
            os.kill(first, signal.SIGKILL)
            break
        time.sleep(0.002)
    else:
        raise AssertionError("never saw the pending merge of alpha")

    # The service reclaims the ticket; killed again while it runs `git commit` for that same step.
    def reclaimed() -> int | None:
        current = running.worker_of(kill_id)
        return current if current not in (None, first) else None

    second = running.until(reclaimed, "the ticket to be reclaimed")
    end = time.monotonic() + 75
    while time.monotonic() < end:
        if _git_child(second, "commit"):
            os.kill(second, signal.SIGKILL)
            break
        time.sleep(0.002)
    else:
        raise AssertionError("never saw the worker commit")

    # The killed ticket ends right: one merge commit for its one branch, nothing merged twice.
    # Also when the kill landed while git held HEAD.lock: the next worker removes what it left.
    killed = running.merge_done(kill_id)
    assert killed["state"] == "done", killed.get("error")
    killed_merge = running("branch_merge.get", ticket_id=kill_id)["merge"]
    assert _sha(kill_repo, "main") == base and _refs(kill_repo, "alpha") == kill_before
    commits = _merge_commits(kill_repo, base, killed_merge["merge_sha"])
    assert [[c[1], c[2]] for c in commits] == [[base, alpha]]
    assert (
        _git(kill_repo, "log", "-1", "--format=%s", commits[0][0]).stdout.strip()
        == "Merge branch 'alpha' into main"
    )

    # The first project came through its own conflict while all that happened.
    done = running.merge_done(accept_id)
    assert done["state"] == "done", done.get("error")
    merge = running("branch_merge.get", ticket_id=accept_id)["merge"]
    assert merge["state"] == "ready" and merge["blocked"] is None
    assert merge["sources"] == [
        {"name": "limpia", "sha": limpia, "state": "done", "now": "same", "inside": None},
        {"name": "conflicto", "sha": conflicto, "state": "done", "now": "same", "inside": None},
    ]
    # Only the user's click moves the destination; the sources are not touched; nothing is fetched.
    assert _sha(repo, "main") == main_sha
    assert _refs(repo, "limpia", "conflicto") == before
    assert not marker.exists()
    assert running("branch_merge.apply", ticket_id=accept_id, merge_sha=merge["merge_sha"])["state"] == "merged"
    assert _sha(repo, "main") == merge["merge_sha"]
    assert _refs(repo, "limpia", "conflicto") == before
    assert not marker.exists()
    resolved = (repo / "demo" / "merge-de-2-ramas-en-main.md").read_text(encoding="utf-8")
    assert "<<<<<<<" not in resolved and "Ronda 1" in resolved
    assert running("branch_merge.get", ticket_id=accept_id)["merge"]["state"] == "merged"
    assert running("branch_merge.list", project_id=pid)["merges"] == []
    # One merge commit per branch, in the order the user chose.
    commits = _merge_commits(repo, main_sha, merge["merge_sha"])
    assert [c[2] for c in commits] == [conflicto, limpia]        # rev-list walks newest first
    assert [
        _git(repo, "log", "-1", "--format=%s", c[0]).stdout.strip() for c in commits
    ] == ["Merge branch 'conflicto' into main", "Merge branch 'limpia' into main"]


def test_unresolvable_merge_beside_a_factory_merge_and_discard_while_running(
    running: Running, tmp_path: Path,
) -> None:
    # One project where a branch merge that cannot be resolved runs beside a factory merge, and a
    # second project whose branch merge is discarded while its worker is merging it.
    repo = tmp_path / "web"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "README.md", "# Web\n")
    # Both sides carry the harness marker with different text: the merged file has it twice inside
    # the conflict, so the demo resolver's edit refuses ("old text is not unique") and the conflict
    # stays unresolved.
    marcada = _branch(repo, "marcada", "demo/merge-de-1-rama-en-main.md", "de la rama\n<!-- demo-round -->A\n")
    pid = running.project(repo)
    # The factory has landed work the user's branch lacks, and the user has their own.
    _git(repo, "checkout", "-q", "factory/integration")
    _commit(repo, "trabajo.txt", "de la factory\n")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "demo/merge-de-1-rama-en-main.md", "del destino\n<!-- demo-round -->B\n")
    own = _commit(repo, "propio.txt", "del usuario\n")
    before = _refs(repo, "marcada")

    factory = running("merge.prepare", project_id=pid)
    assert factory["state"] == "preparing"
    branch = _create(running, pid, ("main", own), [("marcada", marcada)], "stuck")
    branch_id = branch["ticket_id"]

    # The second project runs in parallel: its merge is discarded while the worker is merging.
    other = tmp_path / "otro"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    other_base = _commit(other, "README.md", "# Otro\n")
    pesada = _branch(other, "pesada", "pesada.txt", "pesada\n")
    other_pid = running.project(other)
    other_before = _refs(other, "pesada")
    drop_id = _create(running, other_pid, ("main", other_base), [("pesada", pesada)], "drop")["ticket_id"]
    running.until(lambda: running.worker_of(drop_id), "the worker of the merge to drop")
    other_head = other / ".git" / "worktrees" / drop_id / "MERGE_HEAD"
    running.until(lambda: _try_read(other_head) == pesada, "the merge to be under way", timeout=40)
    assert running("branch_merge.discard", ticket_id=drop_id) == {}
    dropped = running("branch_merge.get", ticket_id=drop_id)["merge"]
    assert dropped["state"] == "discarded" and dropped["ticket_state"] == "cancelled"
    assert running("branch_merge.list", project_id=other_pid)["merges"] == []
    running.until(lambda: running.worker_of(drop_id) is None, "the worker to be gone")
    assert _sha(other, "main") == other_base and _refs(other, "pesada") == other_before
    assert _git(other, "for-each-ref", "refs/factory-graph/pins").stdout == ""

    # The factory merge ended on its own while the branch merge was open, and keeps its result.
    assert running.merge_done(factory["ticket_id"])["state"] == "done"
    current = running("merge.status", project_id=pid)["current"]
    assert current["ticket_id"] == factory["ticket_id"]
    assert current["state"] == "ready" and current["merge_sha"]
    assert running("branch_merge.get", ticket_id=factory["ticket_id"]) == {"merge": None}
    kind, data = running.error("merge.apply", ticket_id=branch_id, merge_sha=current["merge_sha"])
    assert kind == "NOT_FOUND" and data["what"] == "merge"

    # The branch merge stops where the harness cannot resolve, and the question names the branch.
    ticket = running.merge_done(branch_id)
    assert ticket["state"] == "needs_you"
    question = ticket["question"]
    assert question["kind"] == "retry"
    assert "resolver FAILED" in question["question"]
    assert question["context"]["merge"] == {
        "kind": "source", "index": 1, "total": 1, "branch": "marcada", "sha": marcada,
        "files": ["demo/merge-de-1-rama-en-main.md"],
    }
    view = running("branch_merge.get", ticket_id=branch_id)["merge"]
    assert view["state"] == "preparing" and view["ticket_state"] == "needs_you"
    assert view["sources"] == [
        {"name": "marcada", "sha": marcada, "state": "current", "now": "same", "inside": None},
    ]
    assert _sha(repo, "main") == own and _refs(repo, "marcada") == before
    # The factory merge still ends in the user's hands, and the failed branch merge is dropped.
    applied = running("merge.apply", ticket_id=factory["ticket_id"], merge_sha=current["merge_sha"])
    assert applied["state"] == "merged" and _sha(repo, "main") == applied["merge_sha"]
    assert _refs(repo, "marcada") == before
    assert running("branch_merge.discard", ticket_id=branch_id) == {}
    assert running("branch_merge.get", ticket_id=branch_id)["merge"]["state"] == "discarded"
    assert running("ticket.get", id=branch_id)["ticket"]["state"] == "cancelled"
