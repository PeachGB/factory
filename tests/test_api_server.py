from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import stat
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from factory_graph.api import server as api_server
from factory_graph.api.client import Batch, RpcClient, Subscription
from factory_graph.api.schema import Event, TicketRow
from factory_graph.api.server import HANDLERS, RpcError, RpcServer


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _ticket_row(ticket_id: str = "t-12345678", state: str = "queued") -> dict[str, Any]:
    stamp = _now()
    return {
        "id": ticket_id,
        "project_id": "demo",
        "title": "A ticket",
        "kind": "work",
        "template": "free",
        "priority": "normal",
        "state": state,
        "start": "auto",
        "created_at": stamp,
        "updated_at": stamp,
    }


class MemorySource:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.seq = 0
        self.read_calls = 0
        self.read_sizes: list[int] = []
        self._changed = asyncio.Event()
        self._lock = threading.Lock()

    def add(
        self,
        *,
        kind: str = "stage",
        data: dict[str, Any] | None = None,
        ticket_id: str | None = None,
        project_id: str | None = None,
        run_id: int | None = None,
    ) -> Event:
        with self._lock:
            self.seq += 1
            event = Event(
                seq=self.seq,
                at=_now(),
                project_id=project_id,
                ticket_id=ticket_id,
                run_id=run_id,
                kind=kind,
                data=data if data is not None else {"node": "plan", "round": 1},
            )
            self.events.append(event)
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        return event

    def read(
        self,
        after: int,
        limit: int,
        filters: api_server.EventFilter,
    ) -> list[Event]:
        with self._lock:
            self.read_calls += 1
            events = list(self.events)
        result: list[Event] = []
        for event in events:
            if event.seq <= after:
                continue
            if filters.before is not None and event.seq >= filters.before:
                continue
            if filters.ticket_id is not None and event.ticket_id != filters.ticket_id:
                continue
            if filters.project_id is not None and event.project_id != filters.project_id:
                continue
            if filters.run_id is not None and event.run_id != filters.run_id:
                continue
            if filters.kinds is not None and event.kind not in filters.kinds:
                continue
            result.append(event)
            if len(result) >= limit and not filters.latest:
                break
        result = result[-limit:]
        with self._lock:
            self.read_sizes.append(len(result))
        return result

    def last_seq(self) -> int:
        with self._lock:
            return self.seq

    async def wait_change(self, seen: int) -> None:
        while self.last_seq() <= seen:
            changed = self._changed
            if self.last_seq() > seen:
                return
            await changed.wait()


@asynccontextmanager
async def _server(
    path: Path,
    source: MemorySource,
    **kwargs: Any,
) -> AsyncIterator[RpcServer]:
    srv = RpcServer(path, source, **kwargs)
    await srv.start()
    try:
        yield srv
    finally:
        await srv.close()


async def _call(
    client: RpcClient, method: str, params: dict[str, Any] | None = None,
    *, timeout: float = 3.0,
) -> Any:
    return await asyncio.to_thread(client.call, method, params, timeout=timeout)


async def _close(client: RpcClient) -> None:
    await asyncio.to_thread(client.close)


async def _wait_for(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


@pytest.fixture
def handlers() -> Any:
    # Load the real handler modules first so start() cannot overwrite a fake.
    api_server.load_handlers()
    saved = dict(HANDLERS)
    try:
        yield HANDLERS
    finally:
        HANDLERS.clear()
        HANDLERS.update(saved)


def _socket_path(tmp_path: Path) -> Path:
    return tmp_path / "run" / "api.sock"


class _Raw:
    def __init__(self, path: Path, timeout: float = 3.0) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.buffer = bytearray()

    def send(self, message: Any) -> None:
        if isinstance(message, bytes):
            data = message
        else:
            data = (
                json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
        self.sock.sendall(data)

    def read_line(self) -> bytes:
        while True:
            index = self.buffer.find(b"\n")
            if index >= 0:
                raw = bytes(self.buffer[:index])
                del self.buffer[: index + 1]
                return raw
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return b""
            if not chunk:
                return b""
            self.buffer.extend(chunk)

    def read_message(self) -> dict[str, Any]:
        raw = self.read_line()
        assert raw, "expected a message line, got EOF"
        return json.loads(raw.decode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def test_hello_socket_permissions_and_hello_required(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        source.add()
        source.add()
        async with _server(path, source):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            raw = await asyncio.to_thread(_Raw, path)
            try:
                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 1,
                        "method": "ticket.list", "params": {"limit": 10},
                    },
                )
                first = await asyncio.to_thread(raw.read_message)
                assert first["id"] == 1
                assert first["error"]["code"] == -32001
                assert first["error"]["data"] == {"kind": "HELLO_REQUIRED"}
                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 2, "method": "system.hello",
                        "params": {
                            "client": "test", "version": "1", "notify": False,
                        },
                    },
                )
                hello = await asyncio.to_thread(raw.read_message)
                assert hello["id"] == 2
                result = hello["result"]
                assert result["api"] == 1
                assert result["version"] == "0.1.0"
                assert result["pid"] == os.getpid()
                assert isinstance(result["started_at"], str)
                assert result["cursor"] == 2
            finally:
                await asyncio.to_thread(raw.close)

            client = RpcClient(path, timeout=2.0)
            try:
                hello = await asyncio.to_thread(client.hello)
                assert hello["api"] == 1
                assert hello["cursor"] == 2
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_malformed_invalid_and_unknown_requests(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            raw = await asyncio.to_thread(_Raw, path)
            try:
                await asyncio.to_thread(raw.send, b"{not json\n")
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] is None
                assert message["error"]["code"] == -32700
                assert message["error"]["data"] == {"kind": "PARSE"}

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                        "params": {
                            "client": "test", "version": "1", "notify": False,
                        },
                    },
                )
                assert (await asyncio.to_thread(raw.read_message))["id"] == 1

                await asyncio.to_thread(raw.send, [1, 2, 3])
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] is None
                assert message["error"]["code"] == -32600
                assert message["error"]["data"] == {"kind": "INVALID_REQUEST"}

                await asyncio.to_thread(
                    raw.send,
                    {"jsonrpc": "2.0", "id": 2, "method": "nope.method", "params": {}},
                )
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] == 2
                assert message["error"]["code"] == -32601
                assert message["error"]["data"] == {"kind": "UNKNOWN_METHOD"}

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 3, "method": "ticket.get",
                        "params": {"id": "Bad!", "extra": 1},
                    },
                )
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] == 3
                error = message["error"]
                assert error["code"] == -32602
                assert error["data"]["kind"] == "INVALID_PARAMS"
                paths = {issue["path"] for issue in error["data"]["issues"]}
                assert "id" in paths and "extra" in paths
                for issue in error["data"]["issues"]:
                    assert set(issue) >= {"path", "code", "message", "severity"}
                    assert issue["severity"] == "error"

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 4, "method": "ticket.list",
                        "params": {"limit": "not an int"},
                    },
                )
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] == 4
                assert message["error"]["data"]["kind"] == "INVALID_PARAMS"

                # The connection is still usable after errors.
                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 5, "method": "system.hello",
                        "params": {
                            "client": "test", "version": "1", "notify": False,
                        },
                    },
                )
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] == 5
                assert message["result"]["api"] == 1
            finally:
                await asyncio.to_thread(raw.close)

    asyncio.run(scenario())


def test_deep_or_huge_json_gets_a_parse_error_not_silence(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            raw = await asyncio.to_thread(_Raw, path)
            try:
                deep = (
                    b'{"jsonrpc":"2.0","id":1,"method":"system.hello","params":'
                    + b"[" * 10_000 + b"0" + b"]" * 10_000 + b"}\n"
                )
                await asyncio.to_thread(raw.send, deep)
                message = await asyncio.to_thread(raw.read_message)
                # 3.12 runs out of parser stack; 3.14 parses this depth and validation rejects it.
                if message["error"]["data"] == {"kind": "PARSE"}:
                    assert message["id"] is None
                    assert message["error"]["code"] == -32700
                else:
                    assert message["id"] == 1
                    assert message["error"]["code"] == -32602
                    assert message["error"]["data"]["kind"] == "INVALID_PARAMS"

                too_deep = (
                    b'{"jsonrpc":"2.0","id":2,"method":"system.hello","params":'
                    + b"[" * 150_000 + b"0" + b"]" * 150_000 + b"}\n"
                )
                await asyncio.to_thread(raw.send, too_deep)
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] is None
                assert message["error"]["code"] == -32700
                assert message["error"]["data"] == {"kind": "PARSE"}

                huge = (
                    b'{"jsonrpc":"2.0","id":3,"method":"system.hello","params":{"client":"x",'
                    b'"version":"1","notify":false,"n":' + b"9" * 5000 + b"}}\n"
                )
                await asyncio.to_thread(raw.send, huge)
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] is None
                assert message["error"]["code"] == -32700
                assert message["error"]["data"] == {"kind": "PARSE"}

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 4, "method": "system.hello",
                        "params": {"client": "x", "version": "1", "notify": False},
                    },
                )
                assert (await asyncio.to_thread(raw.read_message))["id"] == 4
            finally:
                await asyncio.to_thread(raw.close)

    asyncio.run(scenario())


def test_invalid_unicode_params_and_stored_events_always_get_an_answer(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        source.add(kind="text", data={"text": "\ud800"})
        async with _server(path, source):
            raw = await asyncio.to_thread(_Raw, path)
            try:
                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                        "params": {"client": "x", "version": "1", "notify": False},
                    },
                )
                assert (await asyncio.to_thread(raw.read_message))["id"] == 1

                create = (
                    b'{"jsonrpc":"2.0","id":2,"method":"ticket.create","params":'
                    b'{"project_id":"demo","template":"free","title":"x",'
                    b'"fields":{"description":"\\ud800"},"priority":"normal",'
                    b'"assumptions":[],"answers":[],"start":false}}\n'
                )
                await asyncio.to_thread(raw.send, create)
                message = await asyncio.to_thread(raw.read_message)
                assert message["id"] == 2
                error = message["error"]
                assert error["code"] == -32602 and error["data"]["kind"] == "INVALID_PARAMS"
                assert any(
                    issue["code"] == "invalid_unicode" and issue["path"] == "fields.description"
                    for issue in error["data"]["issues"]
                )

                await asyncio.to_thread(
                    raw.send,
                    {"jsonrpc": "2.0", "id": 3, "method": "event.list", "params": {"limit": 10}},
                )
                listed = await asyncio.to_thread(raw.read_message)
                assert listed["id"] == 3
                assert listed["result"]["events"][0]["data"]["text"] == "\\ud800"

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 4, "method": "event.list",
                        "params": {"before": 2**63, "limit": 10},
                    },
                )
                bad_before = await asyncio.to_thread(raw.read_message)
                assert bad_before["id"] == 4
                assert bad_before["error"]["code"] == -32602
                assert bad_before["error"]["data"]["kind"] == "INVALID_PARAMS"

                await asyncio.to_thread(
                    raw.send,
                    {"jsonrpc": "2.0", "id": 5, "method": "event.subscribe", "params": {"cursor": 0}},
                )
                seen_batch = False
                subscribed = False
                while not (seen_batch and subscribed):
                    message = await asyncio.to_thread(raw.read_message)
                    if message.get("id") == 5:
                        assert "result" in message
                        subscribed = True
                    elif message.get("method") == "event.batch":
                        assert message["params"]["events"][0]["data"]["text"] == "\\ud800"
                        seen_batch = True

                await asyncio.to_thread(
                    raw.send,
                    {
                        "jsonrpc": "2.0", "id": 6, "method": "system.hello",
                        "params": {"client": "x", "version": "1", "notify": False},
                    },
                )
                assert (await asyncio.to_thread(raw.read_message))["id"] == 6
            finally:
                await asyncio.to_thread(raw.close)

    asyncio.run(scenario())


def test_oversize_request_line_errors_and_closes(tmp_path: Path) -> None:
    def exchange(path: Path) -> bytes:
        raw = _Raw(path, timeout=4.0)
        try:
            prefix = b'{"jsonrpc":"2.0","id":1,"method":"system.hello","params":{}}'
            line = prefix + b" " * (api_server.MAX_REQUEST_LINE + 100) + b"\n"
            try:
                raw.send(line)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass
            try:
                raw.sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            got = b""
            try:
                while b"\n" not in got:
                    chunk = raw.sock.recv(65536)
                    if not chunk:
                        break
                    got += chunk
            except (ConnectionResetError, socket.timeout):
                pass
            return got
        finally:
            raw.close()

    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            got = await asyncio.to_thread(exchange, path)
            assert b"\n" in got
            message = json.loads(got.split(b"\n", 1)[0].decode("utf-8"))
            assert message["id"] is None
            assert message["error"]["code"] == -32600
            assert message["error"]["data"] == {"kind": "INVALID_REQUEST"}
            # Server is still healthy after the bad connection.
            client = RpcClient(path, timeout=2.0)
            try:
                hello = await asyncio.to_thread(client.hello)
                assert hello["api"] == 1
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_wrong_uid_is_closed_without_an_answer(tmp_path: Path) -> None:
    def probe(path: Path) -> bytes:
        raw = _Raw(path, timeout=2.0)
        try:
            try:
                raw.send(
                    {
                        "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                        "params": {
                            "client": "x", "version": "1", "notify": False,
                        },
                    }
                )
            except (BrokenPipeError, ConnectionResetError):
                return b""
            try:
                return raw.sock.recv(4096)
            except (ConnectionResetError, socket.timeout):
                return b""
        finally:
            raw.close()

    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(
            path, source, peer_uid_reader=lambda sock: os.getuid() + 1
        ):
            data = await asyncio.to_thread(probe, path)
            assert data == b""
        async with _server(path, source):
            data = await asyncio.to_thread(probe, path)
            assert data != b""

    asyncio.run(scenario())


def test_sync_handler_runs_in_thread_and_async_answers_out_of_order(
    tmp_path: Path, handlers: dict[str, Any]
) -> None:
    main_thread = threading.get_ident()
    seen: list[int] = []

    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()

        def status_handler(ctx: Any, params: Any) -> dict[str, Any]:
            seen.append(threading.get_ident())
            assert ctx.context == {"marker": "yes"}
            assert type(params).__name__ == "SystemStatusParams"
            return {
                "workers": [],
                "jobs": 0,
                "socket": str(path),
                "db_version": 2,
                "unscheduled_repos": [],
            }

        async def slow_handler(ctx: Any, params: Any) -> TicketRow:
            await asyncio.sleep(0.15)
            return TicketRow.model_validate(_ticket_row("t-slow", "running"))

        async def fast_handler(ctx: Any, params: Any) -> TicketRow:
            return TicketRow.model_validate(_ticket_row("t-fast", "running"))

        handlers["system.status"] = status_handler
        handlers["ticket.start"] = slow_handler
        handlers["ticket.interrupt"] = fast_handler
        async with _server(path, source, context={"marker": "yes"}):
            client = RpcClient(path, timeout=3.0)
            try:
                status = await _call(client, "system.status", {})
                assert status["db_version"] == 2
                assert seen and seen[0] != main_thread
            finally:
                await _close(client)

            def out_of_order() -> list[dict[str, Any]]:
                raw = _Raw(path, timeout=3.0)
                try:
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                            "params": {
                                "client": "x", "version": "1", "notify": False,
                            },
                        }
                    )
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 2, "method": "ticket.start",
                            "params": {"id": "t-slow"},
                        }
                    )
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 3, "method": "ticket.interrupt",
                            "params": {"id": "t-fast"},
                        }
                    )
                    return [raw.read_message() for _ in range(3)]
                finally:
                    raw.close()

            messages = await asyncio.to_thread(out_of_order)
            ids = [message["id"] for message in messages]
            assert set(ids) == {1, 2, 3}
            assert ids.index(3) < ids.index(2)
            by_id = {message["id"]: message for message in messages}
            assert by_id[2]["result"]["id"] == "t-slow"
            assert by_id[3]["result"]["id"] == "t-fast"

    asyncio.run(scenario())


def test_rpc_errors_invalid_result_and_unknown_exception(
    tmp_path: Path, handlers: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()

        def bad_state(ctx: Any, params: Any) -> Any:
            raise RpcError(
                "BAD_STATE", "cannot retry now",
                state="done", allowed=["queued"],
            )

        def invalid_result(ctx: Any, params: Any) -> Any:
            return {"id": 123, "nope": True}

        def crashes(ctx: Any, params: Any) -> Any:
            raise RuntimeError("secret-canary-text")

        handlers["ticket.retry"] = bad_state
        handlers["ticket.cancel"] = invalid_result
        handlers["ticket.priority"] = crashes
        async with _server(path, source):
            client = RpcClient(path, timeout=3.0)
            try:
                with pytest.raises(RpcError) as caught:
                    await _call(client, "ticket.retry", {"id": "t-12345678"})
                assert caught.value.code == -32003
                assert caught.value.kind == "BAD_STATE"
                assert caught.value.data == {"state": "done", "allowed": ["queued"]}

                with pytest.raises(RpcError) as caught:
                    await _call(client, "ticket.cancel", {"id": "t-12345678"})
                assert caught.value.code == -32603
                assert caught.value.kind == "INTERNAL"
                assert set(caught.value.data) == {"log_id"}
                assert "nope" not in str(caught.value)

                with pytest.raises(RpcError) as caught:
                    await _call(client, "ticket.priority", {"id": "t-12345678", "priority": "high"})
                assert caught.value.code == -32603
                assert caught.value.kind == "INTERNAL"
                assert "secret-canary-text" not in str(caught.value)
                assert set(caught.value.data) == {"log_id"}
                log_id = caught.value.data["log_id"]
                assert log_id in caplog.text
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_key_set_params_are_never_logged(
    tmp_path: Path, handlers: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    canary = "CANARY-KEY-VALUE-NEVER-LOG"

    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()

        def key_handler(ctx: Any, params: Any) -> Any:
            raise RuntimeError(f"store failed with {params.value}")

        handlers["key.set"] = key_handler
        caplog.set_level(logging.DEBUG)
        async with _server(path, source):
            client = RpcClient(path, timeout=3.0)
            try:
                with pytest.raises(RpcError) as caught:
                    await _call(
                        client, "key.set",
                        {"name": "OPENCODE_API_KEY", "value": canary},
                    )
                assert caught.value.kind == "INTERNAL"
                assert canary not in str(caught.value)
                assert canary not in json.dumps(caught.value.data)
                assert canary not in caplog.text
                assert caught.value.data.get("log_id")
                assert caught.value.data["log_id"] in caplog.text
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_connection_limit_is_sixteen(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            clients = [RpcClient(path, timeout=3.0) for _ in range(16)]
            try:
                for client in clients:
                    hello = await asyncio.to_thread(client.hello)
                    assert hello["api"] == 1

                def extra() -> bytes:
                    raw = _Raw(path, timeout=2.0)
                    try:
                        return raw.read_line()
                    finally:
                        raw.close()

                line = await asyncio.to_thread(extra)
                message = json.loads(line.decode("utf-8"))
                assert message["id"] is None
                assert message["error"]["code"] == -32011
                assert message["error"]["data"] == {
                    "kind": "LIMIT", "what": "connections",
                }
            finally:
                for client in clients:
                    await _close(client)

    asyncio.run(scenario())


def test_parallel_requests_respect_in_flight_limit(
    tmp_path: Path, handlers: dict[str, Any]
) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        active = 0
        peak = 0

        async def handler(ctx: Any, params: Any) -> TicketRow:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.04)
                return TicketRow.model_validate(_ticket_row("t-12345678"))
            finally:
                active -= 1

        handlers["ticket.retry"] = handler
        async with _server(path, source):
            def exchange() -> list[dict[str, Any]]:
                raw = _Raw(path, timeout=4.0)
                try:
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 0, "method": "system.hello",
                            "params": {
                                "client": "x", "version": "1", "notify": False,
                            },
                        }
                    )
                    assert raw.read_message()["id"] == 0
                    for index in range(1, 34):
                        raw.send(
                            {
                                "jsonrpc": "2.0", "id": index,
                                "method": "ticket.retry",
                                "params": {"id": "t-12345678"},
                            }
                        )
                    return [raw.read_message() for _ in range(33)]
                finally:
                    raw.close()

            messages = await asyncio.to_thread(exchange)
            assert sorted(message["id"] for message in messages) == list(range(1, 34))
            assert all("result" in message for message in messages)
            assert peak <= 32
            assert peak >= 2

    asyncio.run(scenario())


def test_event_list_filters_and_cursor(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        source.add(ticket_id="t-a", project_id="p1", run_id=1, kind="stage")
        source.add(ticket_id="t-b", project_id="p1", run_id=2, kind="tool", data={
            "name": "read_file", "args": {}, "ok": True, "result": "x", "ms": 1,
        })
        source.add(ticket_id="t-a", project_id="p2", run_id=1, kind="text", data={"text": "hi"})
        source.add(ticket_id="t-a", project_id="p1", run_id=1, kind="stage")
        async with _server(path, source):
            client = RpcClient(path, timeout=3.0)
            try:
                result = await _call(
                    client, "event.list",
                    {"ticket_id": "t-a", "limit": 10},
                )
                assert result["cursor"] == 4
                assert [e["seq"] for e in result["events"]] == [1, 3, 4]

                result = await _call(
                    client, "event.list",
                    {"project_id": "p1", "kinds": ["stage"], "limit": 10},
                )
                assert [e["seq"] for e in result["events"]] == [1, 4]

                result = await _call(
                    client, "event.list",
                    {"run_id": 1, "after": 1, "before": 4, "limit": 10},
                )
                assert [e["seq"] for e in result["events"]] == [3]
                assert result["cursor"] == 4

                result = await _call(
                    client, "event.list",
                    {"after": 2, "limit": 1},
                )
                assert [e["seq"] for e in result["events"]] == [3]
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_subscriptions_filter_cursor_unsubscribe_and_limits(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source) as srv:
            client = RpcClient(path, timeout=2.0)
            try:
                hello = await asyncio.to_thread(client.hello)
                assert hello["cursor"] == 0

                # No cursor means from now.
                sub_now = await asyncio.to_thread(
                    client.subscribe, cursor=None, kinds=["stage"]
                )
                assert isinstance(sub_now, Subscription)
                assert sub_now.cursor == 0

                source.add(ticket_id="t-a", kind="stage")
                source.add(ticket_id="t-b", kind="tool", data={
                    "name": "read_file", "args": {}, "ok": True,
                    "result": "x", "ms": 1,
                })
                source.add(ticket_id="t-a", kind="stage")
                batch = await asyncio.to_thread(sub_now.next_batch, 2.0)
                assert isinstance(batch, Batch)
                assert batch.subscription == sub_now.subscription
                assert [e["seq"] for e in batch.events] == [1, 3]
                assert batch.cursor == 3

                # Cursor 0 replays only matching events and advances past filtered ones.
                sub_replay = await asyncio.to_thread(
                    client.subscribe, cursor=0, ticket_id="t-a"
                )
                replay = await asyncio.to_thread(sub_replay.next_batch, 2.0)
                assert [e["seq"] for e in replay.events] == [1, 3]
                assert replay.cursor == 3

                # Unsubscribe stops delivery.
                await asyncio.to_thread(sub_now.unsubscribe)
                await _wait_for(
                    lambda: all(
                        sub_now.subscription not in c.subscriptions
                        for c in srv._connections
                    )
                )
                source.add(ticket_id="t-a", kind="stage")
                await asyncio.sleep(0.1)
                assert not client._batches.get(sub_now.subscription)

                # At most eight subscriptions per connection.
                await asyncio.to_thread(sub_replay.unsubscribe)
                extra = []
                try:
                    for _ in range(8):
                        extra.append(
                            await asyncio.to_thread(client.subscribe, cursor=4)
                        )
                    with pytest.raises(RpcError) as caught:
                        await asyncio.to_thread(client.subscribe, cursor=4)
                    assert caught.value.kind == "LIMIT"
                    assert caught.value.data == {"what": "subscriptions"}
                    assert len(extra) == 8
                finally:
                    for sub in extra:
                        await asyncio.to_thread(sub.unsubscribe)
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_batches_are_capped_at_200_events_and_reconnect_from_cursor(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        for index in range(250):
            source.add(ticket_id="t-a" if index % 2 == 0 else "t-b", kind="stage")

        async with _server(path, source):
            first = RpcClient(path, timeout=2.0)
            try:
                sub = await asyncio.to_thread(first.subscribe, cursor=0)
                collected: list[int] = []
                batches = 0
                while len(collected) < 250:
                    batch = await asyncio.to_thread(sub.next_batch, 2.0)
                    batches += 1
                    assert len(batch.events) <= 200
                    collected.extend(int(event["seq"]) for event in batch.events)
                assert collected == list(range(1, 251))
                assert batches >= 2
                saved_cursor = 120
            finally:
                await _close(first)

            for index in range(251, 256):
                source.add(ticket_id="t-a", kind="stage")

            second = RpcClient(path, timeout=2.0)
            try:
                resumed = await asyncio.to_thread(second.subscribe, cursor=saved_cursor)
                seqs: list[int] = []
                cursor = saved_cursor
                while cursor < 255:
                    batch = await asyncio.to_thread(resumed.next_batch, 2.0)
                    seqs.extend(int(e["seq"]) for e in batch.events)
                    cursor = batch.cursor
                assert seqs == list(range(121, 256))
                # No repeats and no misses across the reconnect.
                assert len(seqs) == len(set(seqs))
            finally:
                await _close(second)

    asyncio.run(scenario())


def test_slow_reader_does_not_keep_reading_batches(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        blob = "x" * 2048
        for index in range(1000):
            source.add(ticket_id="t-a", kind="tool", data={
                "name": "read_file", "args": {"path": str(index)},
                "ok": True, "result": blob, "ms": 1,
            })

        async with _server(path, source) as srv:
            def open_and_subscribe() -> socket.socket:
                raw = _Raw(path, timeout=3.0)
                try:
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                            "params": {
                                "client": "slow", "version": "1", "notify": False,
                            },
                        }
                    )
                    raw.read_message()
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 2,
                            "method": "event.subscribe",
                            "params": {"cursor": 0},
                        }
                    )
                    while True:
                        message = raw.read_message()
                        if message.get("id") == 2:
                            assert message["result"]["subscription"] == 1
                            break
                    # Stop reading here; keep only the socket open.
                    return raw.sock
                except BaseException:
                    raw.close()
                    raise

            sock = await asyncio.to_thread(open_and_subscribe)
            try:
                await _wait_for(lambda: source.read_calls >= 1)
                await asyncio.sleep(0.4)
                calls_after_pause = source.read_calls
                await asyncio.sleep(0.4)
                assert source.read_calls == calls_after_pause
                assert source.read_calls <= 3
                assert source.read_calls < 5
                assert all(size <= 200 for size in source.read_sizes)
            finally:
                await asyncio.to_thread(sock.close)
            await _wait_for(lambda: len(srv._connections) == 0)

    asyncio.run(scenario())


def test_subscription_wait_change_delivers_late_events(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            client = RpcClient(path, timeout=2.0)
            try:
                sub = await asyncio.to_thread(client.subscribe, cursor=0)
                # Let the pump go to sleep on wait_change first.
                await asyncio.sleep(0.1)
                source.add(project_id="p1", kind="stage")
                batch = await asyncio.to_thread(sub.next_batch, 2.0)
                assert [e["seq"] for e in batch.events] == [1]
                assert batch.cursor == 1
            finally:
                await _close(client)

    asyncio.run(scenario())


def test_write_timeout_closes_a_stalled_connection(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        blob = "x" * 4096
        for index in range(400):
            source.add(ticket_id="t-a", kind="tool", data={
                "name": "read_file", "args": {"path": str(index)},
                "ok": True, "result": blob, "ms": 1,
            })

        async with _server(path, source, write_timeout=0.2) as srv:
            def handshake() -> socket.socket:
                raw = _Raw(path, timeout=3.0)
                try:
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 1, "method": "system.hello",
                            "params": {
                                "client": "slow", "version": "1", "notify": False,
                            },
                        }
                    )
                    raw.read_message()
                    raw.send(
                        {
                            "jsonrpc": "2.0", "id": 2,
                            "method": "event.subscribe",
                            "params": {"cursor": 0},
                        }
                    )
                    while True:
                        message = raw.read_message()
                        if message.get("id") == 2:
                            break
                    return raw.sock
                except BaseException:
                    raw.close()
                    raise

            sock = await asyncio.to_thread(handshake)
            try:
                await _wait_for(lambda: len(srv._connections) == 0, timeout=3.0)
            finally:
                await asyncio.to_thread(sock.close)

    asyncio.run(scenario())


def test_two_subscriptions_with_filters_both_wake_up_and_the_cursor_passes_filtered_events(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        async with _server(path, source):
            reader, writer = await asyncio.open_unix_connection(str(path))

            async def ask(req_id: int, method: str, params: dict[str, Any]) -> None:
                writer.write((json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n").encode())

            async def read() -> dict[str, Any]:
                return json.loads(await asyncio.wait_for(reader.readline(), 2))

            await ask(1, "system.hello", {"client": "t", "version": "0", "notify": False})
            await ask(2, "event.subscribe", {"kinds": ["done"], "cursor": 0})
            await ask(3, "event.subscribe", {"kinds": ["failed"], "cursor": 0})
            for _ in range(3):
                await read()
            for _ in range(50):
                source.add(kind="stage")
                await asyncio.sleep(0)
            calls = source.read_calls
            await asyncio.sleep(0.2)
            assert source.read_calls - calls < 6          # filtered events do not make the pumps spin
            source.add(kind="done", data={})
            assert [e["kind"] for e in (await read())["params"]["events"]] == ["done"]
            source.add(kind="failed", data={})
            assert [e["kind"] for e in (await read())["params"]["events"]] == ["failed"]
            writer.close()

    asyncio.run(scenario())


def test_event_list_without_a_start_returns_the_newest_events(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = _socket_path(tmp_path)
        source = MemorySource()
        for _ in range(10):
            source.add(kind="stage")
        async with _server(path, source):
            def calls() -> None:
                client = RpcClient(path, timeout=2.0)
                try:
                    newest = client.call("event.list", {"limit": 3})
                    assert [e["seq"] for e in newest["events"]] == [8, 9, 10]
                    older = client.call("event.list", {"limit": 3, "before": 8})
                    assert [e["seq"] for e in older["events"]] == [5, 6, 7]
                    since = client.call("event.list", {"limit": 3, "after": 2})
                    assert [e["seq"] for e in since["events"]] == [3, 4, 5]
                finally:
                    client.close()

            await asyncio.to_thread(calls)

    asyncio.run(scenario())
