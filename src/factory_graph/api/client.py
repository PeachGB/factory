"""Small synchronous Unix-socket JSON-RPC client for scripts, CLI and tests."""
from __future__ import annotations

import json
import socket
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from .. import __version__
from .server import RpcError


@dataclass(frozen=True)
class Batch:
    subscription: int
    events: list[dict[str, Any]]
    cursor: int


class Subscription(Iterator[Batch]):
    def __init__(self, client: "RpcClient", subscription: int, cursor: int) -> None:
        self.client = client
        self.subscription = subscription
        self.cursor = cursor
        self.active = True

    def __iter__(self) -> "Subscription":
        return self

    def __next__(self) -> Batch:
        return self.next_batch()

    def next_batch(self, timeout: float | None = None) -> Batch:
        if not self.active:
            raise StopIteration
        batch = self.client._next_batch(self.subscription, timeout)
        self.cursor = batch.cursor
        return batch

    def unsubscribe(self) -> None:
        if not self.active:
            return
        self.active = False
        self.client.call(
            "event.unsubscribe", {"subscription": self.subscription}
        )


class RpcClient:
    def __init__(
        self,
        path: str | Path,
        *,
        timeout: float = 30.0,
        auto_hello: bool = True,
        client: str = "factory-graph-client",
        version: str = __version__,
        notify: bool = False,
    ) -> None:
        self.path = str(path)
        self.timeout = timeout
        self.auto_hello = auto_hello
        self.client_name = client
        self.version = version
        self.notify = notify
        self._socket: socket.socket | None = None
        self._buffer = bytearray()
        self._next_id = 1
        self._batches: dict[int, deque[Batch]] = {}
        self._hello: dict[str, Any] | None = None

    def __enter__(self) -> "RpcClient":
        self.connect()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _open_socket(self) -> None:
        if self._socket is not None:
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.path)
        except BaseException:
            sock.close()
            raise
        self._socket = sock
        self._buffer = bytearray()

    def connect(self) -> "RpcClient":
        self._open_socket()
        if self.auto_hello and self._hello is None:
            self.hello()
        return self

    def hello(self) -> dict[str, Any]:
        self._open_socket()
        result = self._call(
            "system.hello",
            {
                "client": self.client_name,
                "version": self.version,
                "notify": self.notify,
            },
            timeout=None,
        )
        self._hello = result
        return result

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if self._socket is None:
            self._open_socket()
            if self.auto_hello and self._hello is None and method != "system.hello":
                self.hello()
        result = self._call(method, dict(params or {}), timeout=timeout)
        if method == "system.hello":
            self._hello = result
        return result

    def _call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None,
    ) -> Any:
        if self._socket is None:
            raise ConnectionError("client is not connected")
        request_id = self._next_id
        self._next_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        data = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        deadline = time.monotonic() + (
            self.timeout if timeout is None else timeout
        )
        remaining = max(0.001, deadline - time.monotonic())
        self._socket.settimeout(remaining)
        try:
            self._socket.sendall(data)
        except socket.timeout as exc:
            raise TimeoutError("timed out sending request") from exc
        while True:
            message = self._read_message(deadline)
            if "method" in message and "id" not in message:
                self._route_notification(message)
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                self._raise_error(message["error"])
            return message.get("result")

    @staticmethod
    def _raise_error(error: Mapping[str, Any]) -> None:
        data = error.get("data")
        data = dict(data) if isinstance(data, Mapping) else {}
        kind = str(data.pop("kind", "INTERNAL"))
        exc = RpcError(kind, str(error.get("message", kind)), **data)
        code = error.get("code")
        if isinstance(code, int):
            exc.code = code
        raise exc

    def _route_notification(self, message: Mapping[str, Any]) -> None:
        if message.get("method") != "event.batch":
            return
        params = message.get("params")
        if not isinstance(params, Mapping):
            return
        subscription = params.get("subscription")
        cursor = params.get("cursor")
        events = params.get("events", [])
        if not isinstance(subscription, int) or not isinstance(cursor, int):
            return
        batch = Batch(
            subscription=subscription,
            events=list(events) if isinstance(events, list) else [],
            cursor=cursor,
        )
        self._batches.setdefault(subscription, deque()).append(batch)

    def _next_batch(self, subscription: int, timeout: float | None) -> Batch:
        if self._socket is None:
            raise ConnectionError("client is not connected")
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while True:
            queue = self._batches.get(subscription)
            if queue:
                return queue.popleft()
            message = self._read_message(deadline)
            if "method" in message and "id" not in message:
                self._route_notification(message)
                continue

    def _read_message(self, deadline: float) -> dict[str, Any]:
        if self._socket is None:
            raise ConnectionError("client is not connected")
        while True:
            index = self._buffer.find(b"\n")
            if index >= 0:
                raw = bytes(self._buffer[:index])
                del self._buffer[: index + 1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                return json.loads(raw.decode("utf-8"))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for the API")
            self._socket.settimeout(remaining)
            try:
                chunk = self._socket.recv(65536)
            except socket.timeout as exc:
                raise TimeoutError("timed out waiting for the API") from exc
            if not chunk:
                raise ConnectionError("API connection closed")
            self._buffer.extend(chunk)

    def subscribe(
        self,
        *,
        cursor: int | None = None,
        ticket_id: str | None = None,
        project_id: str | None = None,
        kinds: list[str] | None = None,
        timeout: float | None = None,
    ) -> Subscription:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if ticket_id is not None:
            params["ticket_id"] = ticket_id
        if project_id is not None:
            params["project_id"] = project_id
        if kinds is not None:
            params["kinds"] = kinds
        result = self.call("event.subscribe", params, timeout=timeout)
        return Subscription(
            self, int(result["subscription"]), int(result["cursor"])
        )

    def close(self) -> None:
        sock = self._socket
        self._socket = None
        self._buffer = bytearray()
        self._hello = None
        self._batches.clear()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
