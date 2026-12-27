import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from factory_graph import proc
from factory_graph.contracts import (
    Access,
    CommandResult,
    DiffResult,
    HarnessDeps,
    ModelRef,
    Output,
    RoleRequest,
)
from factory_graph.harness import mcp_server
from factory_graph.harness.mcp_server import MAX_MESSAGE_BYTES, McpServer
from factory_graph.harness.native import ToolOutcome, ToolSpec
from factory_graph.harness.tools import create_toolbox

RELAY = Path(mcp_server.__file__).with_name("mcp_relay.py")


class FakeChecks:
    def __init__(self):
        self.calls = []

    def run(self, command, cwd, access, timeout_s):
        self.calls.append((command, Path(cwd), access, timeout_s))
        return CommandResult(exit_code=0, output="ok\n", timed_out=False, error=None)


class FakeDiff:
    def __init__(self):
        self.calls = []

    def __call__(self, cwd, path):
        self.calls.append((Path(cwd), path))
        return DiffResult(files=("a.txt",), text="DIFF_TEXT", truncated=False)


def _request(cwd, *, access=Access.READ, output=Output.REPORT):
    return RoleRequest(
        ticket_id="t-00000001",
        role="build",
        instructions="instructions",
        task="task",
        cwd=Path(cwd),
        access=access,
        output=output,
        session_id="t-00000001-g0-build-0-0",
        model=ModelRef(provider="p", model="m"),
        timeout_s=42,
        max_turns=10,
    )


def _deps(tmp_path):
    checks = FakeChecks()
    diff = FakeDiff()
    deps = HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: None,
        redact=lambda text: text,
        diff=diff,
        checks=checks,
    )
    return deps, checks, diff


def _server(tmp_path, *, access=Access.READ, output=Output.REPORT, on_call=None):
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True, exist_ok=True)
    deps, checks, diff = _deps(tmp_path)
    toolbox = create_toolbox(_request(worktree, access=access, output=output), deps)
    server = McpServer(toolbox, access, output, on_call=on_call)
    return server, toolbox, worktree, deps, checks, diff


def test_initialize_ping_notifications_and_unknown_method(tmp_path):
    server, toolbox, *_ = _server(tmp_path)
    try:
        response = server.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        assert response["id"] == 1
        assert response["result"]["protocolVersion"] == "2025-06-18"
        assert response["result"]["capabilities"] == {"tools": {}}
        assert response["result"]["serverInfo"]["name"] == "factory"

        fallback = server.handle({"jsonrpc": "2.0", "id": "x", "method": "initialize"})
        assert fallback["result"]["protocolVersion"] == "2025-11-25"
        unknown_version = server.handle({
            "jsonrpc": "2.0", "id": "u", "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        })
        assert unknown_version["result"]["protocolVersion"] == "2025-11-25"

        assert server.handle({
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }) is None
        assert server.handle({
            "jsonrpc": "2.0", "method": "notifications/anything",
        }) is None
        assert server.handle({"jsonrpc": "2.0", "method": "ping"}) is None

        assert server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
            "jsonrpc": "2.0", "id": 2, "result": {},
        }

        unknown = server.handle({
            "jsonrpc": "2.0", "id": 3, "method": "server/discover",
        })
        assert unknown["id"] == 3
        assert unknown["error"]["code"] == -32601
    finally:
        toolbox.close()


def test_tools_list_comes_from_toolbox_and_hides_finishing_tools(tmp_path):
    read_server, read_box, *_ = _server(tmp_path / "read", access=Access.READ)
    write_server, write_box, *_ = _server(tmp_path / "write", access=Access.WRITE)
    try:
        read_tools = read_server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        })["result"]["tools"]
        read_names = [tool["name"] for tool in read_tools]
        assert read_names == ["read_file", "list_dir", "search", "git_diff"]
        assert all("submit_" not in name for name in read_names)
        for tool in read_tools:
            assert tool["inputSchema"]["type"] == "object"
            assert tool["description"]

        write_tools = write_server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        })["result"]["tools"]
        write_names = [tool["name"] for tool in write_tools]
        assert set(write_names) == {
            "read_file", "list_dir", "search", "git_diff", "run_command",
            "write_file", "edit_file", "delete_file",
        }
        assert "submit_report" not in write_names
    finally:
        read_box.close()
        write_box.close()


def test_read_write_and_command_tools_enforce_role_access(tmp_path):
    server, box, worktree, _deps_obj, checks, _diff = _server(
        tmp_path, access=Access.READ,
    )
    (worktree / "a.txt").write_text("alpha beta\n", encoding="utf-8")
    try:
        listed = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        })
        assert [tool["name"] for tool in listed["result"]["tools"]] == [
            "read_file", "list_dir", "search", "git_diff",
        ]
        read = server.handle({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
        })
        assert read["result"]["isError"] is False
        assert "alpha beta" in read["result"]["content"][0]["text"]

        for index, (name, arguments) in enumerate([
            ("write_file", {"path": "x.txt", "content": "bad"}),
            ("edit_file", {"path": "a.txt", "old": "alpha", "new": "bad"}),
            ("delete_file", {"path": "a.txt"}),
            ("run_command", {"command": "echo bad"}),
        ], 3):
            response = server.handle({
                "jsonrpc": "2.0",
                "id": index,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert response["result"]["isError"] is True
            text = response["result"]["content"][0]["text"]
            assert "not available for this role" in text
        assert not (worktree / "x.txt").exists()
        assert (worktree / "a.txt").read_text(encoding="utf-8") == "alpha beta\n"
        assert checks.calls == []

        finishing = server.handle({
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "submit_report", "arguments": {
                "summary": "x", "files_changed": [], "checks_run": [], "risks": [],
            }},
        })
        assert finishing["result"]["isError"] is True
        assert "not available over MCP" in finishing["result"]["content"][0]["text"]
    finally:
        box.close()

    write_server, write_box, worktree, *_ = _server(
        tmp_path / "write", access=Access.WRITE,
    )
    try:
        write = write_server.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "write_file",
                "arguments": {"path": "new.txt", "content": "written\n"},
            },
        })
        assert write["result"]["isError"] is False
        assert (worktree / "new.txt").read_text(encoding="utf-8") == "written\n"
    finally:
        write_box.close()


def test_path_escapes_are_refused_over_mcp(tmp_path):
    server, box, worktree, *_ = _server(tmp_path, access=Access.WRITE)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE_SECRET", encoding="utf-8")
    (worktree / "link").symlink_to(outside, target_is_directory=True)
    try:
        cases = [
            ("read_file", {"path": "../outside/secret.txt"}),
            ("read_file", {"path": str(outside / "secret.txt")}),
            ("read_file", {"path": "link/secret.txt"}),
            ("write_file", {"path": "../outside/evil.txt", "content": "bad"}),
            ("write_file", {"path": "link/evil.txt", "content": "bad"}),
            ("read_file", {"path": ".git/config"}),
        ]
        for index, (name, arguments) in enumerate(cases, 1):
            response = server.handle({
                "jsonrpc": "2.0",
                "id": index,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert response["result"]["isError"] is True
            text = response["result"]["content"][0]["text"]
            assert "OUTSIDE_SECRET" not in text
        assert not (outside / "evil.txt").exists()
        assert (outside / "secret.txt").read_text(encoding="utf-8") == "OUTSIDE_SECRET"
    finally:
        box.close()


@pytest.mark.parametrize(
    "message",
    [
        None,
        [],
        "not an object",
        42,
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 2, "method": 7},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": "bad"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "read_file", "arguments": ["not", "object"]}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
         "params": {"name": "read_file", "arguments": {"path": 123}}},
        {"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": []},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": 5},
    ],
)
def test_malformed_input_never_raises(tmp_path, message):
    server, box, *_ = _server(tmp_path)
    try:
        response = server.handle(message)
        assert isinstance(response, dict)
        assert response["jsonrpc"] == "2.0"
    finally:
        box.close()


def test_messages_over_4_mib_are_refused(tmp_path):
    server, box, *_ = _server(tmp_path)
    try:
        assert MAX_MESSAGE_BYTES == 4 * 1024 * 1024
        response = server.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "read_file",
                "arguments": {"path": "x" * (MAX_MESSAGE_BYTES + 10)},
            },
        })
        assert response["error"]["code"] == -32600
        assert "too large" in response["error"]["message"]
    finally:
        box.close()


def test_ready_gate_blocks_tool_calls_until_init_verified(tmp_path):
    class Box:
        def __init__(self):
            self.calls = []

        def specs(self, access, output):
            return [ToolSpec("read_file", "d", {"type": "object"})]

        def call(self, name, arguments):
            self.calls.append(name)
            return ToolOutcome(text="ok")

    box = Box()
    ready = threading.Event()
    server = McpServer(box, Access.READ, Output.REPORT, ready=ready)
    responses = []

    def call():
        responses.append(server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": "a"}},
        }))

    thread = threading.Thread(target=call)
    thread.start()
    time.sleep(0.1)
    assert box.calls == []
    assert thread.is_alive()
    ready.set()
    thread.join(5)
    assert not thread.is_alive()
    assert box.calls == ["read_file"]
    assert responses[0]["result"]["isError"] is False


def test_ready_gate_timeout_returns_error_without_calling_tool(
    tmp_path, monkeypatch,
):
    class Box:
        def __init__(self):
            self.calls = []

        def specs(self, access, output):
            return [ToolSpec("read_file", "d", {"type": "object"})]

        def call(self, name, arguments):
            self.calls.append(name)
            return ToolOutcome(text="ok")

    box = Box()
    monkeypatch.setattr(mcp_server, "READY_TIMEOUT_S", 0.05)
    server = McpServer(
        box, Access.READ, Output.REPORT, ready=threading.Event(),
    )
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "a"}},
    })
    assert response["result"]["isError"] is True
    assert "not ready" in response["result"]["content"][0]["text"]
    assert box.calls == []


def test_tool_result_text_is_capped_at_30000_chars(tmp_path):
    class Box:
        def specs(self, access, output):
            return [ToolSpec("read_file", "d", {"type": "object"})]

        def call(self, name, arguments):
            return ToolOutcome(text="x" * 100_000)

    server = McpServer(Box(), Access.READ, Output.REPORT)
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "a"}},
    })
    text = response["result"]["content"][0]["text"]
    assert len(text) == mcp_server.MAX_TOOL_RESULT_CHARS == 30_000


def test_tool_calls_are_serialised_and_on_call_reports(tmp_path):
    class SlowToolBox:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.lock = threading.Lock()

        def specs(self, access, output):
            return [ToolSpec("read_file", "d", {"type": "object"})]

        def call(self, name, arguments):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            time.sleep(0.05)
            with self.lock:
                self.active -= 1
            return ToolOutcome(text="ok")

    box = SlowToolBox()
    seen = []
    server = McpServer(
        box, Access.READ, Output.REPORT,
        on_call=lambda name, arguments, outcome: seen.append((name, arguments, outcome.text)),
    )
    responses = []

    def call(index):
        responses.append(server.handle({
            "jsonrpc": "2.0",
            "id": index,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": "a"}},
        }))

    threads = [threading.Thread(target=call, args=(index,)) for index in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert box.max_active == 1
    assert len(responses) == 5
    assert len(seen) == 5


def _connect(path: Path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(str(path))
    return sock


def _recv_line(sock) -> dict:
    data = bytearray()
    while True:
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError("socket closed")
        if chunk == b"\n":
            return json.loads(bytes(data).decode("utf-8"))
        data.extend(chunk)


def _send_line(sock, message: dict) -> None:
    sock.sendall(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")


def test_serve_socket_one_connection_then_listener_closed_and_clean_close(tmp_path):
    server, box, worktree, *_ = _server(tmp_path)
    run_dir = tmp_path / "private"
    run_dir.mkdir(mode=0o700)
    os.chmod(run_dir, 0o700)
    socket_path = run_dir / "s"
    (worktree / "a.txt").write_text("hello\n", encoding="utf-8")
    thread = server.serve(socket_path)
    try:
        assert thread.is_alive()
        first = _connect(socket_path)
        try:
            _send_line(first, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            })
            assert _recv_line(first)["result"]["protocolVersion"] == "2025-06-18"
            _send_line(first, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            _send_line(first, {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
            })
            call = _recv_line(first)
            assert call["id"] == 2
            assert "hello" in call["result"]["content"][0]["text"]
            _send_line(first, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
            assert _recv_line(first) == {"jsonrpc": "2.0", "id": 3, "result": {}}
            first.sendall(b"not json\n")
            try:
                assert first.recv(1) == b""
            except ConnectionResetError:
                pass
        finally:
            first.close()
        thread.join(5)
        assert not thread.is_alive()
        assert not socket_path.exists()
        with pytest.raises(OSError):
            _connect(socket_path)
    finally:
        thread.close()
        box.close()


def test_serve_rejects_wrong_peer_uid(tmp_path, monkeypatch):
    server, box, *_ = _server(tmp_path)
    socket_path = tmp_path / "s"
    monkeypatch.setattr(mcp_server, "_peer_uid", lambda conn: os.getuid() + 1)
    thread = server.serve(socket_path)
    try:
        conn = _connect(socket_path)
        try:
            _send_line(conn, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
            try:
                assert conn.recv(1) == b""
            except ConnectionResetError:
                pass
        finally:
            conn.close()
    finally:
        thread.close()
        box.close()


def test_serve_refuses_oversized_message_without_crashing(tmp_path, monkeypatch):
    server, box, *_ = _server(tmp_path)
    socket_path = tmp_path / "s"
    monkeypatch.setattr(mcp_server, "MAX_MESSAGE_BYTES", 128)
    thread = server.serve(socket_path)
    try:
        conn = _connect(socket_path)
        try:
            conn.sendall(b"x" * 300 + b"\n")
            try:
                assert conn.recv(1) == b""
            except ConnectionResetError:
                pass
        finally:
            conn.close()
        thread.join(5)
        assert not thread.is_alive()
        assert not socket_path.exists()
    finally:
        thread.close()
        box.close()


def test_serve_rejects_too_long_socket_path(tmp_path):
    server, box, *_ = _server(tmp_path)
    try:
        with pytest.raises(ValueError):
            server.serve(tmp_path / ("x" * 120))
    finally:
        box.close()


def test_relay_copies_stdio_to_socket_and_exits_when_socket_closes(tmp_path):
    server, box, worktree, *_ = _server(tmp_path)
    socket_path = tmp_path / "s"
    (worktree / "a.txt").write_text("relayed\n", encoding="utf-8")
    thread = server.serve(socket_path)
    relay = subprocess.Popen(
        [sys.executable, "-I", "-S", str(RELAY), str(socket_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        request = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
        }
        relay.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
        relay.stdin.flush()
        line = relay.stdout.readline()
        response = json.loads(line.decode("utf-8"))
        assert "relayed" in response["result"]["content"][0]["text"]

        relay.stdin.close()
        assert relay.wait(timeout=5) == 0
    finally:
        if relay.poll() is None:
            relay.kill()
            relay.wait()
        thread.close()
        box.close()


def test_relay_exits_when_server_closes_socket(tmp_path):
    server, box, *_ = _server(tmp_path)
    socket_path = tmp_path / "s"
    thread = server.serve(socket_path)
    relay = subprocess.Popen(
        [sys.executable, "-I", "-S", str(RELAY), str(socket_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        relay.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
        relay.stdin.flush()
        assert json.loads(relay.stdout.readline().decode("utf-8"))["id"] == 1
        thread.close()
        assert relay.wait(timeout=5) == 0
    finally:
        if relay.poll() is None:
            relay.kill()
            relay.wait()
        box.close()


def test_handle_returns_error_on_recursion_and_keeps_working(tmp_path):
    server, box, *_ = _server(tmp_path)
    try:
        class Evil(dict):
            def get(self, key, default=None):
                if key == "method":
                    raise RecursionError("boom")
                return super().get(key, default)

        response = server.handle(Evil({"jsonrpc": "2.0", "id": 1}))
        assert response["error"]["code"] in (-32600, -32603)
        assert server.handle({
            "jsonrpc": "2.0", "id": 2, "method": "ping",
        }) == {"jsonrpc": "2.0", "id": 2, "result": {}}
    finally:
        box.close()


def test_serve_encodes_non_utf8_tool_result_and_survives(tmp_path):
    class Box:
        def specs(self, access, output):
            return [ToolSpec("read_file", "d", {"type": "object"})]

        def call(self, name, arguments):
            return ToolOutcome(text="bad \udcff name")

    server = McpServer(Box(), Access.READ, Output.REPORT)
    socket_path = tmp_path / "s"
    thread = server.serve(socket_path)
    try:
        conn = _connect(socket_path)
        try:
            _send_line(conn, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "a"}},
            })
            response = _recv_line(conn)
            assert response["result"]["isError"] is False
            assert "bad " in response["result"]["content"][0]["text"]
            assert "\\udcff" in response["result"]["content"][0]["text"]
        finally:
            conn.close()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        thread.close()


def test_serve_records_lost_when_connection_drops(tmp_path):
    server, box, *_ = _server(tmp_path)
    socket_path = tmp_path / "s"
    thread = server.serve(socket_path)
    try:
        conn = _connect(socket_path)
        conn.sendall(b"not json\n")
        try:
            assert conn.recv(1) == b""
        except ConnectionResetError:
            pass
        conn.close()
        thread.join(5)
        assert server.lost_at is not None
        assert server.lost_reason
    finally:
        thread.close()
        box.close()


def test_close_ends_the_command_that_is_running(tmp_path):
    started = threading.Event()

    class Commands(FakeChecks):
        def run(self, command, cwd, access, timeout_s):
            started.set()
            result = proc.run(["sh", "-c", "sleep 15; touch late"], env=dict(os.environ), cwd=cwd, timeout_s=20)
            return CommandResult(exit_code=result.exit_code, output="", timed_out=False, error=None)

    deps = HarnessDeps(
        state_dir=tmp_path, secret=lambda name: None, redact=lambda text: text, diff=FakeDiff(), checks=Commands(),
    )
    cwd = tmp_path / "wt"
    cwd.mkdir()
    toolbox = create_toolbox(_request(cwd, access=Access.WRITE), deps)
    serving = McpServer(toolbox, Access.WRITE, Output.REPORT).serve(tmp_path / "s")
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(tmp_path / "s"))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "run_command", "arguments": {"command": "x"}}}
    client.sendall(json.dumps(call).encode() + b"\n")
    assert started.wait(5)
    time.sleep(0.2)
    start = time.monotonic()
    serving.close()
    assert time.monotonic() - start < 3 and not serving.is_alive()
    assert not (cwd / "late").exists()
    client.close()
    toolbox.close()
