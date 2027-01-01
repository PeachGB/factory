"""The whole thing as the desktop app sees it: the real service, workers, git and sandbox; only the model is fake."""
from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from factory_graph.api.client import RpcClient
from factory_graph.api.server import RpcError


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )
    return done.stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", f"Edit {name}")
    return git(repo, "rev-parse", "HEAD")


class Flow:
    """A service with one repo, and the calls the app makes."""

    def __init__(self, tmp: Path, *, harness: str = "demo", extra_env: dict[str, str] | None = None) -> None:
        self.harness = harness
        self.repo = tmp / "web"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, "README.md", "# Web\n")
        self.state = tmp / "state"
        self.socket = tmp / "run" / "api.sock"
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(tmp / "home"), "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(tmp / "config"), "XDG_RUNTIME_DIR": str(tmp / "run"),
            "FACTORY_GRAPH_DEMO_DELAY_MS": "5",
        }
        self.env.update(extra_env or {})
        for name in ("home", "config"):
            (tmp / name).mkdir()
        (tmp / "run").mkdir(mode=0o700)
        self.log = tmp / "service.log"
        self.service: subprocess.Popen[bytes] | None = None
        self.client: RpcClient | None = None
        self.start()

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.service = subprocess.Popen(
                [sys.executable, "-m", "factory_graph.cli", "--state-dir", str(self.state), "--harness", self.harness,
                 "serve", "--socket", str(self.socket)],
                env=self.env, stdout=log, stderr=log,
            )
        self.until(self.socket.exists, "the socket")
        self.client = RpcClient(self.socket, timeout=20).connect()

    def stop(self) -> None:
        if self.client is not None:
            self.client.close()
        if self.service is not None and self.service.poll() is None:
            self.service.send_signal(signal.SIGTERM)
            assert self.service.wait(20) == 0

    def until(self, ready: Callable[[], Any], what: str, timeout: float = 40) -> Any:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            found = ready()
            if found:
                return found
            assert self.service is not None and self.service.poll() is None, self.log.read_text()
            time.sleep(0.05)
        raise AssertionError(f"waited too long for {what}\n{self.log.read_text()[-3000:]}")

    def __call__(self, method: str, **params: Any) -> Any:
        assert self.client is not None
        return self.client.call(method, params)

    def error(self, method: str, **params: Any) -> tuple[str, dict[str, Any]]:
        with pytest.raises(RpcError) as caught:
            self(method, **params)
        return caught.value.kind, caught.value.data

    def project(self, **changes: Any) -> dict[str, Any]:
        doc = {**self("project.probe", path=str(self.repo))["suggested"], "checks": ["test -f README.md"], **changes}
        doc.pop("id")               # the service names it
        return self("project.add", doc=doc)

    def ticket(self, project: dict[str, Any], title: str, *, start: bool = True, **more: Any) -> str:
        return self("ticket.create", **{
            "project_id": project["doc"]["id"], "template": "free", "title": title, "fields": {"description": title},
            "priority": "normal", "assumptions": [], "answers": [], "start": start, **more,
        })["id"]

    def reach(self, ticket_id: str, *states: str) -> dict[str, Any]:
        def there() -> dict[str, Any] | None:
            ticket = self("ticket.get", id=ticket_id)["ticket"]
            if ticket["state"] in states:
                return ticket
            assert ticket["state"] not in ("failed", "done", "cancelled"), (ticket, self.log.read_text()[-3000:])
            return None
        return self.until(there, f"{ticket_id} to be {states}")

    def idle(self) -> None:
        self.until(lambda: not self("system.status")["workers"], "the workers to end")


@pytest.fixture
def flow(tmp_path: Path) -> Iterator[Flow]:
    running = Flow(tmp_path)
    try:
        yield running
    finally:
        running.stop()


def test_manual_ticket_is_tried_rejected_approved_and_merged_by_the_user(flow: Flow) -> None:
    project = flow.project(mode="manual", try_command="cat README.md; echo listo")
    pid = project["doc"]["id"]
    before = git(flow.repo, "rev-parse", "main")
    waiting = flow.ticket(project, "Exportar CSV", start=False)
    time.sleep(1.5)
    assert flow("ticket.get", id=waiting)["ticket"]["state"] == "queued"     # manual: nothing starts alone

    flow("ticket.start", id=waiting)
    ticket = flow.reach(waiting, "needs_you")
    question = ticket["question"]
    assert question["kind"] == "approval"
    tree = question["context"]["tree"]
    assert flow.error("ticket.answer", id=waiting, text="dale")[0] == "INVALID_PARAMS"
    assert flow.error("ticket.approve", id=waiting, interrupt_id=question["interrupt_id"], tree="0" * 40)[0] == "CONFLICT"

    # Try it: a copy, apart from the ticket's worktree.
    tried = flow("ticket.try", id=waiting, run=True)
    assert (Path(tried["path"]) / "README.md").is_file() and tried["running"]
    ended = flow.until(
        lambda: [e for e in flow("event.list", ticket_id=waiting, kinds=["try"], limit=50)["events"]
                 if e["data"]["state"] == "ended"], "the try command")
    assert ended[-1]["data"]["exit_code"] == 0
    output = "".join(e["data"].get("output", "") for e in flow("event.list", ticket_id=waiting, kinds=["try"], limit=50)["events"])
    assert "# Web" in output and "listo" in output

    live = flow("ticket.diff", id=waiting, offset=0, limit=100_000)
    assert live["live"] and any(name.startswith("demo/") for name in live["files"])

    flow("ticket.reject", id=waiting, interrupt_id=question["interrupt_id"], tree=tree, feedback="Falta la segunda ronda")
    flow.until(lambda: flow("ticket.get", id=waiting)["ticket"]["question"] is None, "the ticket to go on")
    second = flow.reach(waiting, "needs_you")["question"]
    assert second["context"]["tree"] != tree
    assert flow.error("ticket.approve", id=waiting, interrupt_id=question["interrupt_id"], tree=tree)[0] == "CONFLICT"
    flow("ticket.approve", id=waiting, interrupt_id=second["interrupt_id"], tree=second["context"]["tree"])
    done = flow.reach(waiting, "done")
    flow.idle()

    # Finished work is on its own branch and folder; the user's branch did not move.
    assert git(flow.repo, "rev-parse", "main") == before and git(flow.repo, "status", "--porcelain") == ""
    folder = Path(flow("system.path", kind="integration", id=pid)["path"])
    assert git(folder, "rev-parse", "HEAD") == done["result"]["sha"] and list((folder / "demo").glob("*.md"))
    landed = flow("ticket.diff", id=waiting, offset=0, limit=100_000)
    assert not landed["live"] and landed["files"]

    merge = flow("merge.status", project_id=pid)
    assert merge["ahead"] >= 1 and merge["behind"] == 0 and [t["id"] for t in merge["tickets"]] == [waiting]
    ready = flow("merge.prepare", project_id=pid)
    assert ready["state"] == "ready" and ready["merge_sha"] == done["result"]["sha"]
    assert git(flow.repo, "rev-parse", "main") == before                      # still only prepared
    (flow.repo / "README.md").write_text("editando\n")
    kind, data = flow.error("merge.apply", ticket_id=ready["ticket_id"], merge_sha=ready["merge_sha"])
    assert kind == "MERGE" and data["reason"] == "dirty" and data["files"] == ["README.md"]
    assert (flow.repo / "README.md").read_text() == "editando\n"
    git(flow.repo, "checkout", "--", "README.md")
    applied = flow("merge.apply", ticket_id=ready["ticket_id"], merge_sha=ready["merge_sha"])
    assert applied["state"] == "merged" and git(flow.repo, "rev-parse", "main") == ready["merge_sha"]
    assert list((flow.repo / "demo").glob("*.md")) and git(flow.repo, "status", "--porcelain") == ""
    assert flow("merge.status", project_id=pid)["ahead"] == 0


def test_auto_project_works_through_its_queue_and_a_restart(flow: Flow) -> None:
    project = flow.project(mode="auto")
    first = flow.ticket(project, "Uno", start=False)
    second = flow.ticket(project, "Dos [question]", start=False)
    question = flow.reach(second, "needs_you")
    assert question["question"]["kind"] == "question"
    flow.reach(first, "done")
    flow.stop()
    flow.start()                                    # what waits for the user is still there
    assert flow("ticket.get", id=second)["ticket"]["question"] == question["question"]
    flow("ticket.answer", id=second, interrupt_id=question["question"]["interrupt_id"], text="Simple")
    done = flow.reach(second, "done")
    detail = flow("ticket.get", id=second)
    assert {"lead", "build", "review"} <= {r["role"] for r in detail["runs"]}
    assert all(r["state"] == "ok" and (r["agent"] is None or r["usage"]) for r in detail["runs"]), detail["runs"]
    events = flow("event.list", ticket_id=second, kinds=["tool", "text"], limit=200)["events"]
    assert {e["kind"] for e in events} == {"tool", "text"} and all(e["run_id"] for e in events)
    assert done["result"]["sha"] == git(flow.repo, "rev-parse", "factory/integration")


def _stops(flow: Flow, tickets: list[str]) -> list[dict[str, Any]]:
    return [flow.reach(t, "needs_you")["question"] for t in tickets]


def _diagnoses(flow: Flow, tickets: list[str]) -> int:
    return sum(1 for t in tickets for r in flow("ticket.get", id=t)["runs"] if r["node"] == "diagnose")


def test_one_press_fixes_every_ticket_stopped_for_the_same_thing(flow: Flow) -> None:
    project = flow.project(mode="auto", checks=["sleep 30 # [faster]"], check_timeout_s=10)
    tickets = [flow.ticket(project, name) for name in ("Uno", "Dos", "Tres", "Cuatro")]
    cards = _stops(flow, tickets)
    assert all(q["kind"] == "checks_blocked" and [c["kind"] for c in q["context"]["changes"]] == ["checks"] for q in cards)
    assert _diagnoses(flow, tickets) == 1
    assert not [r for t in tickets for r in flow("ticket.get", id=t)["runs"] if r["role"] == "build"]
    assert flow.error("ticket.fix", id=tickets[2], interrupt_id="another")[0] == "CONFLICT"
    flow("ticket.fix", id=tickets[2], interrupt_id=cards[2]["interrupt_id"])
    for ticket in tickets:                      # the others go on by themselves
        flow.reach(ticket, "done")
    assert flow("project.list")["projects"][0]["doc"]["checks"] == ["test -f README.md"]
    assert _diagnoses(flow, tickets) == 1
    assert flow.error("ticket.fix", id=tickets[2], interrupt_id=cards[2]["interrupt_id"])[0] == "BAD_STATE"


def test_stops_stored_by_the_version_before_recover_when_the_service_starts(flow: Flow) -> None:
    project = flow.project(mode="auto", checks=["sleep 30 # [faster]"], check_timeout_s=10)
    tickets = [flow.ticket(project, name) for name in ("Uno", "Dos", "Tres")]
    _stops(flow, tickets)
    flow.stop()
    # As that version left them: each ticket with a proposal of its own, and the project fixed from another one.
    with sqlite3.connect(flow.state / "queue.db") as db:
        for n, ticket in enumerate(tickets):
            question = json.loads(db.execute("SELECT question_json FROM tickets WHERE id = ?", (ticket,)).fetchone()[0])
            question["context"].pop("settings")
            question["context"]["changes"] = [
                {"kind": "checks", "from": ["sleep 30 # [faster]"], "to": [f"echo {n}"]}, {"kind": "timeout", "from": 10, "to": 60 + n},
            ]
            db.execute("UPDATE tickets SET question_json = ? WHERE id = ?", (json.dumps(question), ticket))
    path = next((Path(flow.env["XDG_CONFIG_HOME"]) / "factory-graph").rglob("projects/*.json"))
    path.write_text(json.dumps({**json.loads(path.read_text()), "checks": ["true"], "check_timeout_s": 1800}))
    flow.start()
    for ticket in tickets:
        flow.reach(ticket, "done")
    assert flow("project.list")["projects"][0]["doc"]["checks"] == ["true"] and _diagnoses(flow, tickets) == 1


def test_a_card_shows_and_applies_only_what_is_left_to_do(flow: Flow) -> None:
    project = flow.project(mode="auto", checks=["sleep 30 # [faster]"], check_timeout_s=10)
    ticket = flow.ticket(project, "Uno")
    asked = _stops(flow, [ticket])[0]
    flow.stop()
    # A folder that nobody allowed yet: the ticket waits for the press although the checks changed.
    folder = Path(flow.env["HOME"]) / ".local/bin"
    folder.mkdir(parents=True)
    with sqlite3.connect(flow.state / "queue.db") as db:
        asked["context"]["changes"].insert(0, {"kind": "path", "tool": "mytool", "to": str(folder)})
        db.execute("UPDATE tickets SET question_json = ? WHERE id = ?", (json.dumps(asked), ticket))
    flow.start()
    now = flow("project.list")["projects"][0]
    flow("project.update", doc={**now["doc"], "checks": ["true"]}, base_hash=now["hash"])
    time.sleep(3)
    shown = flow("ticket.get", id=ticket)["ticket"]
    context = shown["question"]["context"]
    assert shown["state"] == "needs_you" and [c["kind"] for c in context["changes"]] == ["path"]
    assert context["outdated"] is True and context["now"] == {"checks": ["true"], "limit": 10}
    flow("ticket.fix", id=ticket, interrupt_id=asked["interrupt_id"])
    assert flow("project.list")["projects"][0]["doc"]["extra_ro_paths"] == [str(folder)]
    assert flow("project.list")["projects"][0]["doc"]["checks"] == ["true"]


def test_after_a_failed_download_the_next_press_still_fixes_every_ticket(flow: Flow, tmp_path: Path) -> None:
    folder = tmp_path / "packages"
    folder.mkdir()
    wheel, info = folder / "tiny-1.0-py3-none-any.whl", "tiny-1.0.dist-info"
    with zipfile.ZipFile(wheel, "w") as made:
        made.writestr("tiny.py", "")
        made.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: tiny\nVersion: 1.0\n")
        made.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: x\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        made.writestr(f"{info}/RECORD", "".join(f"{name},,\n" for name in ("tiny.py", f"{info}/METADATA", f"{info}/WHEEL", f"{info}/RECORD")))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def serve() -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", port), partial(SimpleHTTPRequestHandler, directory=str(folder)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    needs = f'dependencies = ["tiny @ http://127.0.0.1:{port}/{wheel.name}"]'
    commit(flow.repo, "pyproject.toml", f'[project]\nname = "web"\nversion = "0"\nrequires-python = ">=3.10"\n{needs}\n')
    server = serve()
    try:
        subprocess.run(["uv", "lock"], cwd=flow.repo, check=True, capture_output=True, env={**flow.env, "UV_CACHE_DIR": str(tmp_path / "uv")})
    finally:
        server.shutdown()
        server.server_close()
    commit(flow.repo, "uv.lock", (flow.repo / "uv.lock").read_text())
    missing = "test -d $HOME/.cache/uv || { echo 'getaddrinfo ENOTFOUND pypi.org'; exit 1; }"
    project = flow.project(mode="auto", checks=[missing], check_timeout_s=60)
    tickets = [flow.ticket(project, name) for name in ("Uno", "Dos", "Tres")]
    cards = _stops(flow, tickets)
    flow("ticket.fix", id=tickets[0], interrupt_id=cards[0]["interrupt_id"])

    def again() -> bool:                        # no server: each one stopped once more, or was not sent on
        now = [flow("ticket.get", id=t)["ticket"] for t in tickets]
        return all(t["state"] == "needs_you" for t in now) and any(t["question"]["context"]["cause"] == "prepare" for t in now)

    flow.until(again, "the download to fail", 90)
    time.sleep(3)
    flow.until(again, "every ticket to wait", 90)
    server = serve()
    try:
        asked = flow("ticket.get", id=tickets[1])["ticket"]["question"]
        flow("ticket.fix", id=tickets[1], interrupt_id=asked["interrupt_id"])
        for ticket in tickets:
            flow.until(lambda t=ticket: flow("ticket.get", id=t)["ticket"]["state"] == "done", f"{ticket} to end", 90)
    finally:
        server.shutdown()
        server.server_close()


def test_a_ticket_opens_after_its_project_is_removed(flow: Flow) -> None:
    project = flow.project(mode="auto")
    ticket = flow.ticket(project, "Uno")
    flow.reach(ticket, "done")
    flow.idle()
    flow("project.remove", id=project["doc"]["id"])
    assert flow("ticket.get", id=ticket)["ticket"]["state"] == "done"


def test_running_ticket_is_stopped_and_started_again(flow: Flow) -> None:
    project = flow.project(mode="auto")
    ticket = flow.ticket(project, "Lento [slow]")
    flow.until(lambda: flow("system.status")["workers"], "a worker")
    flow("ticket.interrupt", id=ticket)
    flow.idle()
    row = flow("ticket.get", id=ticket)["ticket"]
    assert row["state"] == "queued" and row["start"] == "hold"
    time.sleep(1.5)
    assert flow("system.status")["workers"] == []
    changed = flow("ticket.change", id=ticket, text="También en inglés", now=False)
    assert changed["ticket_id"] == ticket
    flow("ticket.start", id=ticket)
    done = flow.reach(ticket, "done")
    assert [c["state"] for c in done["changes"]] == ["applied"]
    flow("ticket.change", id=ticket, text="Y en portugués", now=False)
    follow = flow("ticket.list", limit=10)["tickets"]
    assert any(t["parent_id"] == ticket for t in follow)


def test_diverged_branches_are_joined_by_devops_and_only_the_click_moves_main(flow: Flow) -> None:
    project = flow.project(mode="auto")
    pid = project["doc"]["id"]
    ticket = flow.ticket(project, "Uno")
    flow.reach(ticket, "done")
    flow.idle()
    mine = commit(flow.repo, "propio.txt", "del usuario\n")
    assert flow("merge.status", project_id=pid)["behind"] == 1
    merge = flow("merge.prepare", project_id=pid)
    assert merge["state"] == "preparing"
    flow.reach(merge["ticket_id"], "done")
    flow.idle()
    current = flow("merge.status", project_id=pid)["current"]
    assert current["state"] == "ready" and current["blocked"] is None
    assert git(flow.repo, "rev-parse", "main") == mine
    sha = current["merge_sha"]
    assert git(flow.repo, "log", "-1", "--format=%s", sha) == "Merge main into factory/integration"
    flow("merge.apply", ticket_id=merge["ticket_id"], merge_sha=sha)
    assert git(flow.repo, "rev-parse", "main") == sha == git(flow.repo, "rev-parse", "factory/integration")
    assert (flow.repo / "propio.txt").is_file() and (flow.repo / "demo").is_dir()


def test_chat_proposes_and_the_user_confirms(flow: Flow) -> None:
    project = flow.project(mode="manual")
    pid = project["doc"]["id"]
    thread = flow("chat.create", project_id=pid)["id"]
    flow("chat.send", thread_id=thread, text="Agregá un botón para exportar a CSV")

    def answered() -> Any:
        seen = flow("chat.messages", thread_id=thread, limit=10)
        job = seen["pending_job"]
        assert job is None or job["state"] in ("queued", "running", "done"), job
        return seen["messages"][-1] if seen["messages"][-1]["author"] != "user" else None
    message = flow.until(answered, "the answer")
    proposal = message["proposals"][0]
    assert proposal["kind"] == "ticket.create" and flow("ticket.list", limit=10)["tickets"] == []
    made = flow("proposal.confirm", id=proposal["id"])
    assert flow("ticket.list", limit=10)["tickets"][0]["id"] == made["result"]["id"]

    job = flow("ticket.preflight", project_id=pid, template="bug", title="Se cuelga", fields={})["job_id"]
    review = flow.until(lambda: (j := flow("job.get", id=job))["state"] == "done" and j, "the review")
    assert review["result"] and review["error"] is None
    # Reading a project leaves nothing behind in it.
    assert git(flow.repo, "status", "--porcelain") == ""


def test_research_answers_without_touching_the_repo(flow: Flow) -> None:
    project = flow.project(mode="auto")
    branches = git(flow.repo, "for-each-ref", "refs/heads")
    ticket = flow.ticket(
        project, "Qué base conviene", template="research",
        fields={"description": "Qué base conviene", "question": "¿Qué base conviene?"},
    )
    done = flow.reach(ticket, "done")
    flow.idle()
    assert done["result"]["reports"] and "sha" not in done["result"]
    assert git(flow.repo, "for-each-ref", "refs/heads") == branches


def test_manual_run_is_excluded_by_the_service(flow: Flow) -> None:
    project = flow.project(mode="manual")
    ticket = flow.ticket(project, "Espera", start=False)
    result = subprocess.run(
        [
            sys.executable, "-m", "factory_graph.cli", "--state-dir", str(flow.state),
            "--harness", "demo", "run", "--once",
        ],
        env=flow.env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode != 0
    assert flow("ticket.get", id=ticket)["ticket"]["state"] == "queued"


def test_cancel_of_running_ticket_in_paused_project(flow: Flow) -> None:
    project = flow.project(mode="auto")
    ticket = flow.ticket(project, "Lento [slow]")
    flow.until(lambda: flow("system.status")["workers"], "a worker")
    flow("project.pause", id=project["doc"]["id"], paused=True)
    flow("ticket.cancel", id=ticket)
    flow.idle()
    assert flow("ticket.get", id=ticket)["ticket"]["state"] == "cancelled"


def test_cancel_after_interrupt(flow: Flow) -> None:
    project = flow.project(mode="auto")
    ticket = flow.ticket(project, "Lento [slow]")
    flow.until(lambda: flow("system.status")["workers"], "a worker")
    flow("ticket.interrupt", id=ticket)
    flow("ticket.cancel", id=ticket)
    flow.idle()
    time.sleep(1.5)
    assert flow("ticket.get", id=ticket)["ticket"]["state"] == "cancelled"


def test_chat_history_and_model_choice_persist_and_the_job_uses_it(flow: Flow) -> None:
    import sqlite3
    project = flow.project(mode="manual")
    pid = project["doc"]["id"]
    thread = flow("chat.create", project_id=pid)["id"]
    flow("chat.set_model", thread_id=thread, model="claude-code/sonnet")
    flow("chat.send", thread_id=thread, text="Hola")

    def latest_message() -> Any:
        message = flow("chat.messages", thread_id=thread, limit=10)["messages"][-1]
        return message if message["author"] == "factory" else None
    flow.until(latest_message, "the answer")
    with sqlite3.connect(flow.state / "queue.db") as conn:
        row = conn.execute(
            "SELECT usage_json FROM jobs WHERE kind = 'chat' ORDER BY rowid DESC LIMIT 1",
        ).fetchone()
    assert row is not None and json.loads(row[0])["model"] == "sonnet"

    threads = flow("chat.threads", project_id=pid)["threads"]
    assert threads[0]["id"] == thread and threads[0]["title"] == "Hola"
    assert threads[0]["model"] == "claude-code/sonnet"

    # The service restarts: history, title and model are still there.
    flow.stop()
    flow.start()
    threads = flow("chat.threads", project_id=pid)["threads"]
    assert threads[0]["id"] == thread and threads[0]["title"] == "Hola"
    assert threads[0]["model"] == "claude-code/sonnet"
    assert flow("chat.messages", thread_id=thread, limit=10)["messages"][-1]["text"]


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if stat.rsplit(")", 1)[1].strip().startswith("Z"):
            return False
    except OSError:
        return True
    return True


def test_chat_stop_kills_the_real_claude_model_process(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pid_file = tmp_path / "claude.pid"
    claude = bindir / "claude"
    claude.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "auth" ]; then echo \'{"loggedIn":true,"authMethod":"claude.ai"}\'; exit 0; fi\n'
        'echo $$ > "' + str(pid_file) + '"\n'
        "exec sleep 120\n",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    (tmp_path / "claude-config").mkdir()
    flow = Flow(tmp_path, harness="claude-code", extra_env={
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude-config"),
    })
    try:
        project = flow.project(mode="manual")
        pid = project["doc"]["id"]
        thread = flow("chat.create", project_id=pid)["id"]
        flow("chat.set_model", thread_id=thread, model="claude-code/sonnet")
        sent = flow("chat.send", thread_id=thread, text="Hola")
        flow.until(pid_file.exists, "the fake claude process to start")
        model_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _process_alive(model_pid)
        cancelled = flow("job.cancel", id=sent["job_id"])
        assert cancelled["state"] == "cancelled"
        flow.until(lambda: not _process_alive(model_pid), "the model process to be killed", timeout=10)
    finally:
        flow.stop()


def test_a_project_that_repairs_itself_only_calls_when_nothing_else_is_left(flow: Flow) -> None:
    project = flow.project(mode="auto", on_stop="fix")
    stuck = flow.ticket(project, "Uno [fail]")

    def asks() -> dict[str, Any] | None:
        ticket = flow("ticket.get", id=stuck)["ticket"]
        return ticket if ticket["state"] == "needs_you" and ticket["asks"] else None

    ticket = flow.until(asks, "the user to be asked", 120)
    steps = [r["step"] for r in ticket["repairs"]]
    assert ticket["asks"] == "tries" and steps == ["fix", "stronger", "split"]
    assert all(r["what"] and r["why"] and r["did"] is not None for r in ticket["repairs"])

    def codes() -> list[str]:
        with sqlite3.connect(flow.state / "queue.db") as db:
            return [json.loads(row[0])["code"] for row in db.execute(
                "SELECT data FROM events WHERE kind = 'notice' AND ticket_id = ? ORDER BY seq", (stuck,))]

    flow.until(lambda: "ticket_needs_you" in codes(), "the notice")         # written just after the stop
    assert codes() == ["ticket_fixing"] * len(steps) + ["ticket_needs_you"]


def test_checks_are_never_replaced_without_the_user(flow: Flow) -> None:
    project = flow.project(mode="auto", on_stop="fix", checks=["sleep 30 # [faster]"], check_timeout_s=10)
    ticket = flow.reach(flow.ticket(project, "Uno"), "needs_you")
    time.sleep(1)
    assert flow("ticket.get", id=ticket["id"])["ticket"]["state"] == "needs_you"
    assert ticket["asks"] == "permission" and ticket["repairs"] == []
    assert flow("project.list")["projects"][0]["doc"]["checks"] == ["sleep 30 # [faster]"]


def test_a_plan_is_accepted_once_and_its_tickets_run_in_order(flow: Flow, tmp_path: Path) -> None:
    project = flow("project.create", location=str(tmp_path), folder="notas", name="Notas", mode="auto")
    plan = flow.ticket(project, "Notas", template="plan")
    asked = flow.reach(plan, "needs_you")
    assert asked["kind"] == "plan" and asked["question"]["kind"] == "approval"
    shown = [t["title"] for t in asked["question"]["context"]["plan"]["tickets"]]
    assert len(flow("ticket.list", limit=10)["tickets"]) == 1
    flow("ticket.approve", id=plan, interrupt_id=asked["question"]["interrupt_id"], tree=asked["question"]["context"]["tree"])
    ended = flow.reach(plan, "split")
    one, two = (c["id"] for c in ended["result"]["children"])
    assert [c["title"] for c in ended["result"]["children"]] == shown
    waiting = flow("ticket.get", id=two)["ticket"]
    assert waiting["state"] != "queued" or waiting["waits_for"] in (None, {"id": one, "title": shown[0]})
    for ticket in (one, two):
        flow.until(lambda t=ticket: flow("ticket.get", id=t)["ticket"]["state"] == "done", f"{ticket} to end", 120)
    with sqlite3.connect(flow.state / "queue.db") as db:
        when = dict(db.execute("SELECT ticket_id || kind, MIN(seq) FROM events WHERE kind IN ('claimed', 'done') GROUP BY ticket_id, kind"))
    assert when[two + "claimed"] > when[one + "done"]


def test_a_project_created_from_scratch_runs_a_ticket_and_merges_it(flow: Flow, tmp_path: Path) -> None:
    project = flow("project.create", location=str(tmp_path), folder="nuevo", name="Nuevo", mode="auto")
    pid, repo = project["doc"]["id"], tmp_path / "nuevo"
    ticket = flow.ticket(project, "Primero")
    done = flow.reach(ticket, "done")
    flow.idle()
    ready = flow("merge.prepare", project_id=pid)
    assert ready["state"] == "ready" and ready["merge_sha"] == done["result"]["sha"]
    applied = flow("merge.apply", ticket_id=ready["ticket_id"], merge_sha=ready["merge_sha"])
    assert applied["state"] == "merged" and git(repo, "rev-parse", "main") == ready["merge_sha"]
    assert list((repo / "demo").glob("*.md")) and git(repo, "status", "--porcelain") == ""
