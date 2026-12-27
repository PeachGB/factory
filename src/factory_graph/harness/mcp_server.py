"""Minimal MCP JSON-RPC server over one Unix socket for our ToolBox.

Claude Code reaches this through mcp_relay.py. Access is enforced by the same
ToolBox the native harness uses; finishing tools are not exposed here because
Claude finishes through structured output.
"""
from __future__ import annotations

import json
import os
import select
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import proc
from ..contracts import Access, Output
from .errors import utf8_safe
from .native import ToolBox, ToolOutcome

MAX_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_TOOL_RESULT_CHARS = 30_000
MAX_SOCKET_PATH_BYTES = 107
READY_TIMEOUT_S = 10.0
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
KNOWN_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25",
})
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_PEERCRED_FORMAT = "3i"


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _safe_id(value: Any) -> Any:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int, float)) or value is None:
        return value
    return None


def _peer_uid(conn: socket.socket) -> int | None:
    try:
        raw = conn.getsockopt(
            socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize(_PEERCRED_FORMAT),
        )
        _pid, uid, _gid = struct.unpack(_PEERCRED_FORMAT, raw)
        return uid
    except OSError:
        return None


class McpServer:
    def __init__(
        self,
        toolbox: ToolBox,
        access: Access,
        output: Output,
        on_call: Callable[[str, dict[str, Any], ToolOutcome], None] | None = None,
        ready: threading.Event | None = None,
    ) -> None:
        self._toolbox = toolbox
        self._access = access
        self._output = output
        self._on_call = on_call
        self._ready = ready
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self.lost_reason: str | None = None
        self.lost_at: float | None = None
        self.lost_by_us = False         # we ended the connection, so the peer did not decide to

    def _specs(self):
        return self._toolbox.specs(self._access, self._output)

    def _visible_specs(self):
        return [spec for spec in self._specs() if not spec.finishing]

    def _record_lost(self, reason: str, *, by_us: bool = False) -> None:
        if self._closed.is_set() or self.lost_reason is not None:
            return
        self.lost_by_us = by_us
        self.lost_reason = reason
        self.lost_at = time.monotonic()

    def handle(self, message: dict) -> dict | None:
        try:
            response = self._handle(message)
        except RecursionError:
            request_id = _safe_id(message.get("id")) if isinstance(message, dict) else None
            response = _error(request_id, -32600, "invalid request")
        except Exception as exc:
            request_id = _safe_id(message.get("id")) if isinstance(message, dict) else None
            response = _error(request_id, -32603, f"internal error: {type(exc).__name__}")
        if response is None:
            return None
        return utf8_safe(response)

    def _handle(self, message: dict) -> dict | None:
        if not isinstance(message, dict):
            return _error(None, -32600, "invalid request")
        request_id = _safe_id(message.get("id"))
        try:
            encoded = json.dumps(message, separators=(",", ":")).encode("utf-8")
        except Exception:
            return _error(request_id, -32600, "invalid request")
        if len(encoded) > MAX_MESSAGE_BYTES:
            return _error(request_id, -32600, "message too large")
        method = message.get("method")
        if not isinstance(method, str):
            return _error(request_id, -32600, "invalid request")
        if method.startswith("notifications/") or "id" not in message:
            return None
        try:
            if method == "initialize":
                params = message.get("params")
                protocol = params.get("protocolVersion") if isinstance(params, dict) else None
                version = (
                    protocol
                    if isinstance(protocol, str) and protocol in KNOWN_PROTOCOL_VERSIONS
                    else DEFAULT_PROTOCOL_VERSION
                )
                return _result(request_id, {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "factory", "version": "0.1.0"},
                })
            if method == "ping":
                return _result(request_id, {})
            if method == "tools/list":
                return _result(request_id, {
                    "tools": [
                        {
                            "name": spec.name,
                            "description": spec.description,
                            "inputSchema": spec.input_schema,
                        }
                        for spec in self._visible_specs()
                    ],
                })
            if method == "tools/call":
                return self._call_tool(request_id, message.get("params"))
            return _error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:
            return _error(request_id, -32603, f"internal error: {type(exc).__name__}")

    def _wait_ready(self) -> bool:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            if self._ready.wait(min(0.05, max(0.0, deadline - time.monotonic()))):
                return True
            if self._closed.is_set() or time.monotonic() >= deadline:
                return False

    def _call_tool(self, request_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            return _error(request_id, -32602, "invalid params")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _error(request_id, -32602, "invalid params")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        specs = self._specs()
        finishing = {spec.name for spec in specs if spec.finishing}
        if self._ready is not None and not self._wait_ready():
            return _result(request_id, {
                "content": [{"type": "text", "text": "error: MCP server not ready"}],
                "isError": True,
            })
        with self._lock:
            if self._closed.is_set():
                return _result(request_id, {
                    "content": [{
                        "type": "text",
                        "text": "error: MCP server is closed",
                    }],
                    "isError": True,
                })
            if name in finishing:
                outcome = ToolOutcome(
                    text=f"error: tool {name!r} is not available over MCP",
                    is_error=True,
                )
            else:
                try:
                    outcome = self._toolbox.call(name, arguments)
                except Exception as exc:
                    outcome = ToolOutcome(
                        text=f"error: {type(exc).__name__}", is_error=True,
                    )
            if self._on_call is not None:
                self._on_call(name, arguments, outcome)
        text = outcome.text if isinstance(outcome.text, str) else str(outcome.text)
        text = utf8_safe(text)[:MAX_TOOL_RESULT_CHARS]
        return _result(request_id, {
            "content": [{"type": "text", "text": text}],
            "isError": bool(outcome.is_error),
        })

    def serve(self, socket_path: str | Path) -> "_ServeThread":
        path = str(socket_path)
        if len(os.fsencode(path)) > MAX_SOCKET_PATH_BYTES:
            raise ValueError("Unix socket path is too long")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(path)
            os.chmod(path, 0o600)
            sock.listen(1)
            sock.settimeout(0.2)
        except BaseException:
            sock.close()
            raise
        thread = _ServeThread(self, sock, path)
        thread.start()
        return thread


class _ServeThread(threading.Thread):
    def __init__(self, server: McpServer, sock: socket.socket, path: str) -> None:
        super().__init__(daemon=True, name="mcp-server")
        self._server = server
        self._sock = sock
        self._path = path
        self._stop_event = threading.Event()
        self._conn_lock = threading.Lock()
        self._conn: socket.socket | None = None

    def run(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    conn, _address = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                if _peer_uid(conn) != os.getuid():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
                with self._conn_lock:
                    self._conn = conn
                self._sock.close()          # one client per run: nobody else gets to connect
                by_us = True
                try:
                    by_us = not self._handle(conn)
                finally:
                    if not self._stop_event.is_set() and not self._server._closed.is_set():
                        self._server._record_lost("MCP connection closed", by_us=by_us)
                    with self._conn_lock:
                        if self._conn is conn:
                            self._conn = None
                    try:
                        conn.close()
                    except OSError:
                        pass
                break
        except Exception as exc:
            self._server._record_lost(f"MCP server error: {type(exc).__name__}", by_us=True)
        finally:
            try:
                self._sock.close()
            except OSError:
                pass
            try:
                os.unlink(self._path)
            except OSError:
                pass
            if not self._stop_event.is_set() and not self._server._closed.is_set():
                self._server._record_lost("MCP server stopped", by_us=True)

    def _handle(self, conn: socket.socket) -> bool:
        """Serve until one side ends it. True when that was the peer."""
        buf = bytearray()
        while not self._stop_event.is_set():
            try:
                ready, _, _ = select.select([conn], [], [], 0.2)
            except (OSError, ValueError):
                return False
            if not ready:
                continue
            try:
                chunk = conn.recv(65536)
            except OSError:
                return True
            if not chunk:
                return not buf or self._stop_event.is_set() or self._dispatch(conn, bytes(buf))
            buf.extend(chunk)
            while True:
                if self._stop_event.is_set() or self._server._closed.is_set():
                    return False
                index = buf.find(b"\n")
                if index < 0:
                    break
                line = bytes(buf[:index])
                del buf[:index + 1]
                if not self._dispatch(conn, line):
                    return False
            if len(buf) > MAX_MESSAGE_BYTES:
                return False
        return False

    def _dispatch(self, conn: socket.socket, line: bytes) -> bool:
        if self._stop_event.is_set() or self._server._closed.is_set():
            return False
        if len(line) > MAX_MESSAGE_BYTES:
            return False
        if not line.strip():
            return True
        try:
            text = line.decode("utf-8")
            message = json.loads(text)
        except Exception:
            return False
        try:
            response = self._server.handle(message)
        except Exception:
            return False
        if response is not None:
            self._send(conn, response)
        return True

    def _send(self, conn: socket.socket, response: dict[str, Any]) -> None:
        try:
            data = json.dumps(
                utf8_safe(response), separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")
            conn.sendall(data + b"\n")
        except Exception:
            pass

    def close(self) -> None:
        self._server._closed.set()
        self._stop_event.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._conn_lock:
            conn = self._conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if threading.current_thread() is not self:
            # A call that is still running must not touch the worktree after the role ends.
            while self.is_alive():
                proc.kill_running(self.ident)
                self.join(0.1)
