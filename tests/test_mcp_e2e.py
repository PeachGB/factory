"""Acceptance B2, B5 and B6 against the real service, the demo harness and temporary XDG folders."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from factory_graph.api.client import RpcClient
from test_mcp_stdio import (
    BAD_STATE_TEXT,
    CURRENT_STATE_TEXT,
    DISCARDED_TEXT,
    FILED_TEXT,
    HELLO_REFUSED_TEXT,
    LIMIT_PENDING_TEXT,
    META_SERVER,
    NOT_FOUND_TEXT,
    SERVICE_DOWN_TEXT,
    Client,
    McpProc,
)

ROOT = Path(__file__).resolve().parents[1]
DEMO_DELAY_MS = "5"

_OLD_SERVICE_WRAPPER = (
    "import sys\n"
    "from pydantic import BaseModel, ConfigDict\n"
    "from factory_graph.api import schema\n"
    "class OldHello(BaseModel):\n"
    "    model_config = ConfigDict(extra='forbid')\n"
    "    client: str\n"
    "    version: str\n"
    "    notify: bool\n"
    "schema.METHODS['system.hello'] = schema.Method(\n"
    "    OldHello, schema.METHODS['system.hello'].result, (), False)\n"
    "from factory_graph.cli import main\n"
    "raise SystemExit(main(['--state-dir', sys.argv[1], '--harness', 'demo', 'serve']))\n"
)


@pytest.fixture
def short_tmp():
    base = Path("/tmp/opencode")
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="fg-mcp-", dir=str(base)))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
    )


def _repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "Initial",
    )
    return repo


class RealService:
    """The real service over its default socket, in temporary XDG folders."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / "state"
        self.socket = root / "run" / "factory-graph" / "api.sock"
        self.log = root / "service.log"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state-xdg"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "FACTORY_GRAPH_DEMO_DELAY_MS": DEMO_DELAY_MS,
        }
        for name in ("home", "config", "state-xdg"):
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / "run").mkdir(mode=0o700, parents=True, exist_ok=True)
        self.proc: subprocess.Popen[bytes] | None = None

    def log_text(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            return ""

    def start(self, *, old_hello: bool = False) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        with self.log.open("ab") as log:
            if old_hello:
                command = [
                    sys.executable,
                    "-c",
                    _OLD_SERVICE_WRAPPER,
                    str(self.state),
                ]
            else:
                command = [
                    sys.executable,
                    "-m",
                    "factory_graph.cli",
                    "--state-dir",
                    str(self.state),
                    "--harness",
                    "demo",
                    "serve",
                ]
            self.proc = subprocess.Popen(
                command,
                env=self.env,
                cwd=str(ROOT),
                stdout=log,
                stderr=log,
            )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert self.proc is not None
            if self.proc.poll() is not None:
                raise AssertionError(f"service exited early:\n{self.log_text()}")
            if self.socket.exists():
                try:
                    client = RpcClient(self.socket, timeout=3).connect()
                except Exception:
                    time.sleep(0.03)
                    continue
                client.close()
                return
            time.sleep(0.03)
        raise AssertionError(f"service did not become ready:\n{self.log_text()}")

    def stop(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            raise AssertionError(f"service did not stop:\n{self.log_text()}")
        assert code == 0, self.log_text()

    def freeze(self) -> None:
        assert self.proc is not None
        self.proc.send_signal(signal.SIGSTOP)

    def kill_frozen(self) -> None:
        proc = self.proc
        self.proc = None
        assert proc is not None
        proc.kill()
        proc.wait(timeout=5)

    def force_close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


@pytest.fixture
def service(short_tmp: Path):
    instance = RealService(short_tmp)
    try:
        yield instance
    finally:
        instance.force_close()


@pytest.fixture
def mcp_processes(service: RealService):
    started: list[McpProc] = []

    def make(*, era: str = "modern", wrapper: str | None = None) -> Any:
        env = dict(service.env)
        env.pop("FACTORY_GRAPH_SOCKET", None)
        if wrapper is not None:
            command = [sys.executable, "-c", wrapper]
        else:
            command = [sys.executable, "-m", "factory_graph.entry", "mcp"]
        proc = McpProc(command, env)
        started.append(proc)
        if era == "none":
            return proc
        return Client(proc, era)

    yield make
    for proc in started:
        proc.cleanup()


def _app(service: RealService) -> RpcClient:
    return RpcClient(service.socket, timeout=20).connect()


def _add_project(
    service: RealService,
    repo: Path,
    *,
    mode: str = "manual",
    name: str = "Demo Project",
) -> str:
    with RpcClient(service.socket, timeout=20) as app:
        suggested = app.call("project.probe", {"path": str(repo)})["suggested"]
        suggested.pop("id")
        suggested.update(
            mode=mode,
            name=name,
            checks=["test -f README.md"],
        )
        return app.call("project.add", {"doc": suggested})["doc"]["id"]


def _project(app: RpcClient, pid: str) -> dict[str, Any]:
    return next(
        p for p in app.call("project.list", {})["projects"]
        if p["doc"]["id"] == pid
    )


def _tool_text(reply: dict[str, Any]) -> str:
    return reply["result"]["content"][0]["text"]


def _tool_json(reply: dict[str, Any]) -> tuple[str, Any]:
    sentence, separator, payload = _tool_text(reply).partition("\n")
    assert separator == "\n"
    return sentence, json.loads(payload)


def _wait_ticket(
    service: RealService,
    app: RpcClient,
    ticket_id: str,
    state: str,
    timeout: float = 40.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ticket = app.call("ticket.get", {"id": ticket_id})["ticket"]
        if ticket["state"] == state:
            return ticket
        if ticket["state"] in ("failed", "cancelled") and state not in (
            "failed",
            "cancelled",
        ):
            raise AssertionError(
                f"ticket {ticket_id} ended {ticket['state']}:\n{service.log_text()}"
            )
        time.sleep(0.05)
    raise AssertionError(
        f"ticket {ticket_id} did not reach {state}:\n{service.log_text()}"
    )


def test_acceptance_b2_real_service_lifecycle_and_hello_refusal(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    client = mcp_processes()

    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is True
    assert _tool_text(reply) == SERVICE_DOWN_TEXT

    service.start()
    pid = _add_project(service, repo)
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is False
    assert _tool_json(reply)[1] == {
        "projects": [{"id": pid, "name": "Demo Project"}]
    }

    service.stop()
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is True
    assert _tool_text(reply) == SERVICE_DOWN_TEXT

    service.start()
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is False
    assert _tool_json(reply)[1] == {
        "projects": [{"id": pid, "name": "Demo Project"}]
    }

    service.freeze()
    message = client.make_message(
        "tools/call", {"name": "list_projects", "arguments": {}}
    )
    client.proc.send(message)
    time.sleep(0.2)
    service.kill_frozen()
    reply = client.proc.recv_json(timeout=5.0)
    assert reply["id"] == message["id"]
    assert reply["result"]["isError"] is True
    assert _tool_text(reply) == SERVICE_DOWN_TEXT

    service.start()
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is False

    service.stop()
    service.start(old_hello=True)
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is True
    assert _tool_text(reply) == HELLO_REFUSED_TEXT

    service.stop()
    service.start()
    reply = client.call_tool("list_projects", {})
    assert reply["result"]["isError"] is False


def test_acceptance_b5_twenty_mcp_processes_and_app_connect(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    service.start()
    pid = _add_project(service, repo)
    clients = [mcp_processes() for _ in range(20)]
    for client in clients:
        assert client.proc.proc.poll() is None
        reply = client.call_tool("list_projects", {})
        assert reply["result"]["isError"] is False
        sentence, payload = _tool_json(reply)
        assert sentence == CURRENT_STATE_TEXT
        assert payload == {"projects": [{"id": pid, "name": "Demo Project"}]}
    with _app(service) as app:
        projects = app.call("project.list", {})["projects"]
        assert [p["doc"]["id"] for p in projects] == [pid]
    for client in clients:
        assert client.proc.proc.poll() is None
    service.stop()


def test_acceptance_b6_end_to_end_real_service(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    service.start()
    try:
        pid = _add_project(service, repo, mode="auto")
        client = mcp_processes()
        create_args = {
            "project_id": pid,
            "template": "feature",
            "title": "Agregar saludo",
            "fields": {
                "description": "Agregar un saludo en el README",
                "motivation": "Probar MCP",
            },
        }
        reply = client.call_tool("create_ticket", create_args)
        assert reply["result"]["isError"] is False
        assert reply["result"]["resultType"] == "complete"
        assert reply["result"]["_meta"][META_SERVER]["name"] == "factory-graph"
        sentence, created = _tool_json(reply)
        assert sentence == FILED_TEXT
        assert created["request_id"].startswith("r-")
        assert created["request_state"] == "pending"
        assert created["kind"] == "ticket"
        assert created["project_id"] == pid
        assert created["title"] == "Agregar saludo"
        assert created["ticket_id"] is None
        assert created["new_ticket_id"] is None
        assert created["ticket_state"] is None
        assert created["waiting_for"] is None
        assert created["repeated"] is False
        assert set(created) == {
            "request_id",
            "request_state",
            "kind",
            "project_id",
            "title",
            "ticket_id",
            "new_ticket_id",
            "ticket_state",
            "waiting_for",
            "repeated",
        }
        rid = created["request_id"]

        repeated = client.call_tool("create_ticket", create_args)
        assert repeated["result"]["isError"] is False
        repeat_sentence, again = _tool_json(repeated)
        assert repeat_sentence == FILED_TEXT
        assert again["request_id"] == rid
        assert again["repeated"] is True

        time.sleep(3.0)
        with _app(service) as app:
            assert (
                app.call("ticket.list", {"project_id": pid, "limit": 200})[
                    "tickets"
                ]
                == []
            )
            requests = app.call(
                "request.list",
                {"project_id": pid, "states": ["pending"]},
            )["requests"]
            assert [r["id"] for r in requests] == [rid]
            assert requests[0]["client"] == "test 1"
            assert "Agregar un saludo en el README" in requests[0]["text"]
            confirmed = app.call(
                "request.confirm", {"id": rid, "start": False}
            )
            ticket_id = confirmed["ticket_id"]
            assert ticket_id.startswith("t-")
            done = _wait_ticket(service, app, ticket_id, "done")
            assert done["state"] == "done"

            status_reply = client.call_tool(
                "ticket_status", {"id": ticket_id}
            )
            assert status_reply["result"]["isError"] is False
            status_sentence, status = _tool_json(status_reply)
            assert status_sentence == CURRENT_STATE_TEXT
            assert status["request_id"] == rid
            assert status["request_state"] == "confirmed"
            assert status["kind"] == "ticket"
            assert status["project_id"] == pid
            assert status["title"] == "Agregar saludo"
            assert status["ticket_id"] == ticket_id
            assert status["new_ticket_id"] is None
            assert status["ticket_state"] == "done"
            assert status["waiting_for"] is None
            assert status["repeated"] is False

            change_reply = client.call_tool(
                "request_change",
                {"id": ticket_id, "text": "Cambiar el saludo"},
            )
            assert change_reply["result"]["isError"] is False
            change_sentence, change = _tool_json(change_reply)
            assert change_sentence == FILED_TEXT
            change_rid = change["request_id"]
            assert change_rid.startswith("r-")
            assert change["request_state"] == "pending"
            assert change["kind"] == "change"
            assert change["project_id"] == pid
            assert change["title"] == "Agregar saludo"
            assert change["ticket_id"] == ticket_id
            assert change["ticket_state"] == "done"
            assert change["waiting_for"] is None
            assert change["repeated"] is False

            time.sleep(3.0)
            target = app.call("ticket.get", {"id": ticket_id})["ticket"]
            assert target["changes"] == []
            assert [
                t["id"]
                for t in app.call(
                    "ticket.list", {"project_id": pid, "limit": 200}
                )["tickets"]
            ] == [ticket_id]

            moved = app.call(
                "request.confirm", {"id": change_rid, "start": False}
            )
            new_id = moved["ticket_id"]
            assert new_id.startswith("t-")
            assert new_id != ticket_id
            new_ticket = app.call("ticket.get", {"id": new_id})["ticket"]
            assert new_ticket["title"] == "Cambiar el saludo"
            assert new_ticket["state"] in ("queued", "running", "done")
            target_after = app.call("ticket.get", {"id": ticket_id})["ticket"]
            assert target_after["changes"][-1]["state"] == "moved"
            assert target_after["changes"][-1]["new_ticket_id"] == new_id
    finally:
        service.stop()


def test_real_service_tool_results_and_error_texts(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    service.start()
    try:
        pid = _add_project(service, repo)
        client = mcp_processes()

        reply = client.call_tool("list_projects", {})
        assert _tool_json(reply)[1] == {
            "projects": [{"id": pid, "name": "Demo Project"}]
        }

        reply = client.call_tool("ticket_status", {"id": "t-00000000"})
        assert reply["result"]["isError"] is True
        assert _tool_text(reply) == NOT_FOUND_TEXT

        reply = client.call_tool(
            "request_change", {"id": "t-00000000", "text": "Cualquier cosa"}
        )
        assert reply["result"]["isError"] is True
        assert _tool_text(reply) == NOT_FOUND_TEXT

        reply = client.call_tool(
            "create_ticket",
            {
                "project_id": pid,
                "template": "feature",
                "title": "X",
                "fields": {"description": "D"},
                "start": "now",
            },
        )
        assert reply["result"]["isError"] is True
        assert _tool_text(reply) == "Invalid arguments: start: extra_forbidden"

        create_args = {
            "project_id": pid,
            "template": "feature",
            "title": "Pedido real",
            "fields": {"description": "Hacer algo"},
        }
        reply = client.call_tool("create_ticket", create_args)
        sentence, created = _tool_json(reply)
        assert sentence == FILED_TEXT
        rid = created["request_id"]
        assert created["request_state"] == "pending"

        repeated = client.call_tool("create_ticket", create_args)
        repeated_sentence, again = _tool_json(repeated)
        assert repeated_sentence == FILED_TEXT
        assert again["request_id"] == rid
        assert again["repeated"] is True

        with _app(service) as app:
            requests = app.call(
                "request.list", {"project_id": pid, "states": ["pending"]}
            )["requests"]
            assert [r["id"] for r in requests] == [rid]
            assert requests[0]["client"] == "test 1"
            app.call("request.discard", {"id": rid})
            assert app.call("ticket.list", {"project_id": pid, "limit": 200})[
                "tickets"
            ] == []

            reply = client.call_tool("create_ticket", create_args)
            discarded_sentence, discarded = _tool_json(reply)
            assert discarded_sentence == DISCARDED_TEXT
            assert discarded["request_id"] == rid
            assert discarded["request_state"] == "discarded"
            assert discarded["repeated"] is True

            created_ticket = app.call(
                "ticket.create",
                {
                    "project_id": pid,
                    "template": "free",
                    "title": "Target",
                    "fields": {"description": "Target"},
                    "priority": "normal",
                    "assumptions": [],
                    "answers": [],
                    "start": False,
                },
            )
            ticket_id = created_ticket["id"]
            app.call("ticket.cancel", {"id": ticket_id})
            reply = client.call_tool(
                "request_change",
                {"id": ticket_id, "text": "Cambiar algo"},
            )
            assert reply["result"]["isError"] is True
            assert _tool_text(reply) == BAD_STATE_TEXT
            reply = client.call_tool("ticket_status", {"id": ticket_id})
            status_sentence, status = _tool_json(reply)
            assert status_sentence == CURRENT_STATE_TEXT
            assert status["request_id"] is None
            assert status["request_state"] is None
            assert status["kind"] is None
            assert status["ticket_id"] == ticket_id
            assert status["ticket_state"] == "cancelled"
    finally:
        service.stop()


def test_real_service_limit_pending_text(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    service.start()
    try:
        pid = _add_project(service, repo)
        client = mcp_processes()
        ids = []
        for index in range(20):
            reply = client.call_tool(
                "create_ticket",
                {
                    "project_id": pid,
                    "template": "feature",
                    "title": f"Pedido {index}",
                    "fields": {"description": "Hacer algo"},
                },
            )
            assert reply["result"]["isError"] is False
            sentence, created = _tool_json(reply)
            assert sentence == FILED_TEXT
            ids.append(created["request_id"])
        reply = client.call_tool(
            "create_ticket",
            {
                "project_id": pid,
                "template": "feature",
                "title": "Pedido 21",
                "fields": {"description": "Hacer algo"},
            },
        )
        assert reply["result"]["isError"] is True
        assert _tool_text(reply) == LIMIT_PENDING_TEXT
        repeat = client.call_tool(
            "create_ticket",
            {
                "project_id": pid,
                "template": "feature",
                "title": "Pedido 0",
                "fields": {"description": "Hacer algo"},
            },
        )
        assert repeat["result"]["isError"] is False
        sentence, again = _tool_json(repeat)
        assert sentence == FILED_TEXT
        assert again["request_id"] == ids[0]
        assert again["repeated"] is True
    finally:
        service.stop()


def test_real_service_set_project_checks_confirm_and_discard(
    service: RealService, mcp_processes
) -> None:
    repo = _repo(service.root)
    service.start()
    try:
        pid = _add_project(service, repo)
        client = mcp_processes()
        arguments = {
            "project_id": pid,
            "checks": ["python -m pytest", "ruff check ."],
        }
        reply = client.call_tool("set_project_checks", arguments)
        assert reply["result"]["isError"] is False
        sentence, filed = _tool_json(reply)
        assert sentence == FILED_TEXT
        assert filed["request_id"].startswith("r-")
        assert filed["request_state"] == "pending"
        assert filed["kind"] == "checks"
        assert filed["project_id"] == pid
        assert filed["title"] == ""
        assert filed["ticket_id"] is None
        assert filed["new_ticket_id"] is None
        assert filed["ticket_state"] is None
        assert filed["waiting_for"] is None
        assert filed["repeated"] is False
        rid = filed["request_id"]

        repeated = client.call_tool("set_project_checks", arguments)
        repeat_sentence, again = _tool_json(repeated)
        assert repeat_sentence == FILED_TEXT
        assert again["request_id"] == rid
        assert again["repeated"] is True

        with _app(service) as app:
            project = _project(app, pid)
            assert project["doc"]["checks"] == ["test -f README.md"]
            requests = app.call(
                "request.list", {"project_id": pid, "states": ["pending"]},
            )["requests"]
            assert [r["id"] for r in requests] == [rid]
            assert requests[0]["checks"] == ["python -m pytest", "ruff check ."]
            assert requests[0]["checks_changed"] is False
            assert app.call(
                "request.confirm", {"id": rid, "start": False},
            ) == {"ticket_id": None}
            project = _project(app, pid)
            assert project["doc"]["checks"] == ["python -m pytest", "ruff check ."]
            status_reply = client.call_tool("ticket_status", {"id": rid})
            status_sentence, status = _tool_json(status_reply)
            assert status_sentence == CURRENT_STATE_TEXT
            assert status["request_state"] == "confirmed"
            assert status["kind"] == "checks"

            second = client.call_tool(
                "set_project_checks",
                {"project_id": pid, "checks": ["echo other"]},
            )
            assert second["result"]["isError"] is False
            second_sentence, second_filed = _tool_json(second)
            assert second_sentence == FILED_TEXT
            app.call("request.discard", {"id": second_filed["request_id"]})
            project = _project(app, pid)
            assert project["doc"]["checks"] == ["python -m pytest", "ruff check ."]
    finally:
        service.stop()
