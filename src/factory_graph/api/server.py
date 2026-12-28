"""Unix-socket JSON-RPC 2.0 server for the API (sections 2.4, 3.1, 3.2).

Handlers register with ``@handler("method.name")`` and have the signature
``handler(ctx: RequestContext, params: ParamsModel)``. They may be sync
(run in a worker thread) or async. Returning a model instance or a JSON
object is validated against the method's result model before sending.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import secrets
import socket
import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from .. import __version__
from ..harness.errors import utf8_safe
from .schema import (
    ERRORS,
    METHODS,
    Event,
    EventListParams,
    EventListResult,
    EventSubscribeParams,
    EventSubscribeResult,
    EventUnsubscribeParams,
    EventUnsubscribeResult,
    Issue,
    SystemHelloParams,
    SystemHelloResult,
)

logger = logging.getLogger(__name__)

MAX_REQUEST_LINE = 1024 * 1024
MAX_RESPONSE_LINE = 8 * 1024 * 1024
MAX_CONNECTIONS = 16
MAX_IN_FLIGHT = 32
MAX_SUBSCRIPTIONS = 8
MAX_BATCH_EVENTS = 200
MAX_BATCH_BYTES = 1024 * 1024
WRITE_TIMEOUT = 30.0
_READ_CHUNK = 64 * 1024

HANDLER_MODULES = (
    "h_system",
    "h_projects",
    "h_tickets",
    "h_chat",
    "h_docs",
    "h_providers",
    "h_merge",
    "h_branch_merge",
    "h_external",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class EventFilter:
    """Filters passed to an EventSource read. `after` is exclusive."""

    ticket_id: str | None = None
    project_id: str | None = None
    run_id: int | None = None
    kinds: tuple[str, ...] | None = None
    before: int | None = None
    latest: bool = False       # the newest `limit` matches instead of the oldest


@runtime_checkable
class EventSource(Protocol):
    """The storage port behind events; tests use an in-memory source."""

    def read(self, after: int, limit: int, filters: EventFilter) -> list[Event]:
        """Return up to `limit` matching events with seq > after, ascending."""
        ...

    def last_seq(self) -> int:
        """Return the newest committed sequence number (0 when empty)."""
        ...

    async def wait_change(self, seen: int) -> None:
        """Return once last_seq() > seen, at once if it already is. Many callers wait at the same time."""
        ...


class RpcError(Exception):
    """An error meant for the client. Extra fields become the error data."""

    def __init__(self, kind: str, message: str = "", **data: Any) -> None:
        super().__init__(message or kind)
        self.kind = kind
        self.message = message or kind
        self.data = data
        self.code = ERRORS[kind].code if kind in ERRORS else -32603


@dataclass
class RequestContext:
    server: "RpcServer"
    connection: "Connection"
    context: Any = None


@dataclass(eq=False)
class Connection:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    hello_done: bool = False
    notify: bool = False
    external: str | None = None
    next_subscription: int = 1
    subscriptions: dict[int, asyncio.Task[None]] = field(default_factory=dict)
    in_flight: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(MAX_IN_FLIGHT)
    )
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    task: asyncio.Task[Any] | None = None
    buffer: bytearray = field(default_factory=bytearray)
    closed: bool = False
    dropped: bool = False


Handler = Callable[[RequestContext, Any], Any]
HANDLERS: dict[str, Handler] = {}


def handler(name: str) -> Callable[[Handler], Handler]:
    if name not in METHODS:
        raise KeyError(f"unknown API method: {name}")

    def register(fn: Handler) -> Handler:
        HANDLERS[name] = fn
        return fn

    return register


def translate(exc: Exception) -> RpcError | None:
    """An error of the core as one for the client; imported late because errors.py needs RpcError."""
    from .errors import translate as known

    return known(exc)


def load_handlers() -> None:
    """Import the handler modules that live in this package, when present."""
    import importlib

    package = __package__ or "factory_graph.api"
    for module_name in HANDLER_MODULES:
        full_name = f"{package}.{module_name}"
        try:
            importlib.import_module(full_name)
        except ModuleNotFoundError as exc:
            if exc.name != full_name:
                raise


def _peer_uid(sock: Any) -> int:
    raw = sock.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
    )
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)


def _encode(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(
            utf8_safe(payload), ensure_ascii=False, separators=(",", ":"),
        ) + "\n"
    ).encode("utf-8")


def _invalid_unicode_path(value: Any, root: str = "$") -> str | None:
    """The path of the first string that cannot be encoded as UTF-8, if any."""
    stack: list[tuple[str, Any]] = [(root, value)]
    while stack:
        path, item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return path
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str):
                    try:
                        key.encode("utf-8")
                    except UnicodeEncodeError:
                        return f"{path}.<key>"
                    child_path = f"{path}.{key}"
                else:
                    child_path = path
                stack.append((child_path, child))
        elif isinstance(item, list):
            for index, child in enumerate(item):
                stack.append((f"{path}[{index}]", child))
    return None


def _error_payload(
    kind: str,
    message: str,
    data: dict[str, Any] | None = None,
    req_id: Any = None,
) -> dict[str, Any]:
    spec = ERRORS[kind]
    validated = spec.data.model_validate(data or {})
    fields = validated.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": spec.code,
            "message": message,
            "data": {"kind": kind, **fields},
        },
    }


def _validation_issues(exc: ValidationError) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for error in exc.errors():
        loc = [str(part) for part in error.get("loc", ()) if part != "__root__"]
        issue = Issue(
            path=".".join(loc) if loc else "$",
            code=str(error.get("type", "invalid")),
            message=str(error.get("msg", "invalid")),
            severity="error",
        )
        issues.append(issue.model_dump(mode="json", exclude_none=True))
    return issues


class RpcServer:
    def __init__(
        self,
        socket_path: str | Path,
        source: EventSource,
        *,
        version: str = __version__,
        peer_uid_reader: Callable[[Any], int] | None = None,
        write_timeout: float = WRITE_TIMEOUT,
        context: Any = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.source = source
        self.version = version
        self.started_at = _now()
        self.peer_uid_reader = peer_uid_reader or _peer_uid
        self.write_timeout = write_timeout
        self.context = context
        self.uid = os.getuid()
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[Connection] = set()
        self._bound = False

    async def start(self) -> None:
        load_handlers()
        parent = self.socket_path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(self.socket_path))
        except BaseException:
            sock.close()
            raise
        finally:
            os.umask(old_umask)
        sock.setblocking(False)
        os.chmod(self.socket_path, 0o600)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client, sock=sock
            )
        except BaseException:
            sock.close()
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
            raise
        self._bound = True

    async def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
        for conn in list(self._connections):
            await self._drop(conn)
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
        if self._bound:
            self._bound = False
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        sock = writer.get_extra_info("socket")
        allowed = False
        try:
            if sock is not None:
                allowed = int(self.peer_uid_reader(sock)) == self.uid
        except Exception:
            allowed = False
        if not allowed:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass
            return
        if len(self._connections) >= MAX_CONNECTIONS:
            payload = _error_payload(
                "LIMIT", "too many connections", {"what": "connections"}, None
            )
            try:
                writer.write(_encode(payload))
                await asyncio.wait_for(writer.drain(), timeout=self.write_timeout)
            except Exception:
                pass
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass
            logger.debug("refused connection: limit reached")
            return
        conn = Connection(reader=reader, writer=writer)
        conn.task = asyncio.current_task()
        self._connections.add(conn)
        try:
            await self._serve_connection(conn)
        finally:
            await self._drop(conn)

    async def _serve_connection(self, conn: Connection) -> None:
        while not conn.closed:
            raw, too_long = await self._read_line(conn)
            if too_long:
                await self._send_error(
                    conn, None, "INVALID_REQUEST", "request line too large"
                )
                self._abort(conn)
                break
            if raw is None:
                break
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                await self._send_error(conn, None, "PARSE", "invalid UTF-8")
                continue
            try:
                message = json.loads(text)
            except (ValueError, RecursionError):
                await self._send_error(conn, None, "PARSE", "invalid JSON")
                continue
            if not isinstance(message, dict):
                await self._send_error(
                    conn, None, "INVALID_REQUEST", "request must be one object"
                )
                continue
            has_id = "id" in message
            req_id = message.get("id")
            if has_id and not (
                req_id is None
                or isinstance(req_id, str)
                or (isinstance(req_id, int) and not isinstance(req_id, bool))
            ):
                await self._send_error(
                    conn, None, "INVALID_REQUEST", "invalid request id"
                )
                continue
            method = message.get("method")
            if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
                await self._send_error(
                    conn, req_id, "INVALID_REQUEST", "invalid request"
                )
                continue
            params = message.get("params", {})
            if params is None:
                params = {}
            if not isinstance(params, dict):
                issue = Issue(
                    path="$",
                    code="type_error",
                    message="params must be an object",
                    severity="error",
                ).model_dump(mode="json", exclude_none=True)
                await self._send_error(
                    conn, req_id, "INVALID_PARAMS", "invalid params",
                    {"issues": [issue]},
                )
                continue
            bad_path = _invalid_unicode_path(params)
            if bad_path is not None:
                issue = Issue(
                    path=bad_path.removeprefix("$."), code="invalid_unicode",
                    message="text is not valid Unicode", severity="error",
                ).model_dump(mode="json", exclude_none=True)
                await self._send_error(
                    conn, req_id, "INVALID_PARAMS", "invalid params",
                    {"issues": [issue]},
                )
                continue
            if not conn.hello_done and method != "system.hello":
                await self._send_error(
                    conn, req_id, "HELLO_REQUIRED",
                    "system.hello must be called first",
                )
                continue
            if method not in METHODS:
                await self._send_error(
                    conn, req_id, "UNKNOWN_METHOD",
                    f"unknown method: {method}",
                )
                continue
            if method != "system.hello" and method.startswith("external.") != (conn.external is not None):
                await self._send_error(
                    conn, req_id, "UNKNOWN_METHOD",
                    f"unknown method: {method}",
                )
                continue
            spec = METHODS[method]
            try:
                validated = spec.params.model_validate(params)
            except ValidationError as exc:
                await self._send_error(
                    conn, req_id, "INVALID_PARAMS", "invalid params",
                    {"issues": _validation_issues(exc)},
                )
                continue
            except RecursionError:
                issue = Issue(
                    path="$", code="recursion", message="params are nested too deeply",
                    severity="error",
                ).model_dump(mode="json", exclude_none=True)
                await self._send_error(
                    conn, req_id, "INVALID_PARAMS", "invalid params",
                    {"issues": [issue]},
                )
                continue
            if method == "system.hello" and not conn.hello_done:
                conn.hello_done = True
                conn.external = getattr(validated, "external", None)
                conn.notify = False if conn.external is not None else bool(
                    getattr(validated, "notify", False)
                )
            await conn.in_flight.acquire()
            task = asyncio.create_task(
                self._dispatch(conn, method, validated, req_id, has_id)
            )
            conn.tasks.add(task)

            def _done(finished: asyncio.Task[Any], conn: Connection = conn) -> None:
                conn.tasks.discard(finished)
                try:
                    finished.exception()
                except (asyncio.CancelledError, Exception):
                    pass

            task.add_done_callback(_done)

    async def _read_line(self, conn: Connection) -> tuple[bytes | None, bool]:
        while True:
            index = conn.buffer.find(b"\n")
            if index >= 0:
                raw = bytes(conn.buffer[:index])
                del conn.buffer[: index + 1]
                if len(raw) > MAX_REQUEST_LINE:
                    return None, True
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                return raw, False
            if len(conn.buffer) > MAX_REQUEST_LINE:
                return None, True
            try:
                chunk = await conn.reader.read(_READ_CHUNK)
            except (ConnectionError, OSError):
                return None, False
            if not chunk:
                return None, False
            conn.buffer.extend(chunk)

    async def _dispatch(
        self,
        conn: Connection,
        method: str,
        params: BaseModel,
        req_id: Any,
        has_id: bool,
    ) -> None:
        try:
            fn = HANDLERS.get(method)
            if fn is None:
                log_id = secrets.token_hex(8)
                logger.error(
                    "rpc %s log_id=%s failed: no handler registered",
                    method, log_id,
                )
                if has_id:
                    await self._send_error(
                        conn, req_id, "INTERNAL", "internal error",
                        {"log_id": log_id},
                    )
                return
            ctx = RequestContext(
                server=self, connection=conn, context=self.context
            )
            try:
                if inspect.iscoroutinefunction(fn):
                    raw_result = await fn(ctx, params)
                else:
                    raw_result = await asyncio.to_thread(fn, ctx, params)
                    if inspect.isawaitable(raw_result):
                        raw_result = await raw_result
            except RpcError as exc:
                if has_id:
                    await self._send_error(
                        conn, req_id, exc.kind, exc.message, exc.data
                    )
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                known = translate(exc)
                if known is not None:
                    if has_id:
                        await self._send_error(conn, req_id, known.kind, known.message, known.data)
                    return
                log_id = secrets.token_hex(8)
                self._log_failure(method, log_id, exc)
                if has_id:
                    await self._send_error(
                        conn, req_id, "INTERNAL", "internal error",
                        {"log_id": log_id},
                    )
                return
            if not has_id:
                return
            result_spec = METHODS[method].result
            try:
                if isinstance(raw_result, result_spec):
                    result = raw_result
                elif isinstance(raw_result, BaseModel):
                    result = result_spec.model_validate(
                        raw_result.model_dump(mode="json", by_alias=True)
                    )
                elif raw_result is None and not result_spec.model_fields:
                    result = result_spec()
                else:
                    result = result_spec.model_validate(raw_result)
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": result.model_dump(mode="json", by_alias=True),
                }
            except Exception as exc:
                log_id = secrets.token_hex(8)
                self._log_failure(method, log_id, exc)
                await self._send_error(
                    conn, req_id, "INTERNAL", "internal error",
                    {"log_id": log_id},
                )
                return
            await self._send(conn, payload)
        finally:
            conn.in_flight.release()

    def _log_failure(
        self, method: str, log_id: str, exc: BaseException
    ) -> None:
        if method == "key.set":
            logger.error(
                "rpc %s log_id=%s failed (%s)",
                method, log_id, type(exc).__name__,
            )
            return
        logger.error(
            "rpc %s log_id=%s failed", method, log_id, exc_info=exc
        )

    async def _send_error(
        self,
        conn: Connection,
        req_id: Any,
        kind: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        try:
            payload = _error_payload(kind, message, data, req_id)
        except Exception as exc:
            log_id = secrets.token_hex(8)
            logger.error(
                "invalid error payload log_id=%s (%s)",
                log_id, type(exc).__name__,
            )
            payload = _error_payload(
                "INTERNAL", "internal error", {"log_id": log_id}, req_id
            )
        await self._send(conn, payload)

    async def _send(self, conn: Connection, payload: dict[str, Any]) -> bool:
        try:
            data = _encode(payload)
        except Exception as exc:
            log_id = secrets.token_hex(8)
            logger.error(
                "could not encode response log_id=%s (%s)",
                log_id, type(exc).__name__,
            )
            data = _encode(
                _error_payload(
                    "INTERNAL", "internal error", {"log_id": log_id},
                    payload.get("id"),
                )
            )
        if len(data) > MAX_RESPONSE_LINE:
            log_id = secrets.token_hex(8)
            logger.error("response too large log_id=%s", log_id)
            data = _encode(
                _error_payload(
                    "INTERNAL", "internal error", {"log_id": log_id},
                    payload.get("id"),
                )
            )
        return await self._write_raw(conn, data)

    async def _write_raw(self, conn: Connection, data: bytes) -> bool:
        if conn.closed:
            return False
        try:
            async with conn.send_lock:
                if conn.closed:
                    return False
                conn.writer.write(data)
                await asyncio.wait_for(
                    conn.writer.drain(), timeout=self.write_timeout
                )
                return True
        except TimeoutError:
            self._abort(conn)
            return False
        except (ConnectionError, OSError, RuntimeError):
            self._abort(conn)
            return False

    def _abort(self, conn: Connection) -> None:
        if conn.closed:
            return
        conn.closed = True
        task = conn.task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        current = asyncio.current_task()
        for pump in list(conn.subscriptions.values()):
            if pump is not current:
                pump.cancel()
        conn.subscriptions.clear()
        try:
            conn.writer.close()
        except Exception:
            pass

    async def _drop(self, conn: Connection) -> None:
        self._connections.discard(conn)
        conn.closed = True
        if conn.task is not None and conn.task is not asyncio.current_task():
            conn.task.cancel()
        if not conn.dropped:
            conn.dropped = True
            current = asyncio.current_task()
            tasks = list(conn.tasks) + list(conn.subscriptions.values())
            for task in tasks:
                if task is not current:
                    task.cancel()
            conn.subscriptions.clear()
            try:
                conn.writer.close()
            except Exception:
                pass
        try:
            await asyncio.wait_for(conn.writer.wait_closed(), timeout=1.0)
        except Exception:
            pass

    async def _pump_subscription(
        self,
        conn: Connection,
        subscription: int,
        cursor: int,
        filters: EventFilter,
    ) -> None:
        current = asyncio.current_task()
        try:
            while not conn.closed:
                # Asked before the read: everything up to `seen` that the read does not return was filtered out.
                seen = int(await asyncio.to_thread(self.source.last_seq))
                events = await asyncio.to_thread(
                    self.source.read, cursor, MAX_BATCH_EVENTS, filters
                )
                if not events:
                    cursor = max(cursor, seen)
                    await self.source.wait_change(cursor)
                    continue
                dicts: list[dict[str, Any]] = []
                for item in events:
                    model = (
                        item if isinstance(item, Event)
                        else Event.model_validate(item)
                    )
                    data = utf8_safe(model.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ))
                    dicts.append(data)
                prefix_str = (
                    '{"jsonrpc":"2.0","method":"event.batch","params":'
                    f'{{"subscription":{subscription},"events":['
                )
                prefix = prefix_str.encode("utf-8")
                selected_bytes: list[bytes] = []
                selected_len = 0
                new_cursor = cursor
                for data in dicts:
                    seq = int(data.get("seq", new_cursor))
                    item = json.dumps(
                        data, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    suffix = f'],"cursor":{seq}}}}}'.encode("utf-8")
                    added = len(item) + (1 if selected_bytes else 0)
                    if selected_bytes and (
                        len(prefix) + selected_len + added + len(suffix) + 1
                        > MAX_BATCH_BYTES
                    ):
                        break
                    selected_bytes.append(item)
                    selected_len += added
                    new_cursor = seq
                line = (
                    prefix
                    + b",".join(selected_bytes)
                    + f'],"cursor":{new_cursor}}}}}'.encode("utf-8")
                    + b"\n"
                )
                if not await self._write_raw(conn, line):
                    break
                cursor = new_cursor
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("event subscription failed")
            self._abort(conn)
        finally:
            if conn.subscriptions.get(subscription) is current:
                conn.subscriptions.pop(subscription, None)


# --- built-in handlers -------------------------------------------------------


@handler("system.hello")
async def _handle_hello(
    ctx: RequestContext, params: SystemHelloParams
) -> SystemHelloResult:
    cursor = await asyncio.to_thread(ctx.server.source.last_seq)
    return SystemHelloResult(
        api=1,
        version=ctx.server.version,
        pid=os.getpid(),
        started_at=ctx.server.started_at,
        cursor=int(cursor),
    )


@handler("event.list")
async def _handle_event_list(
    ctx: RequestContext, params: EventListParams
) -> EventListResult:
    source = ctx.server.source
    cursor = int(await asyncio.to_thread(source.last_seq))
    filters = EventFilter(
        ticket_id=params.ticket_id,
        project_id=params.project_id,
        run_id=params.run_id,
        kinds=tuple(params.kinds) if params.kinds is not None else None,
        before=params.before,
        latest=params.after is None,     # without a start, the end is what a reader wants
    )
    after = params.after if params.after is not None else 0
    raw_events = await asyncio.to_thread(source.read, after, params.limit, filters)
    events: list[Event] = []
    for item in raw_events:
        event = item if isinstance(item, Event) else Event.model_validate(item)
        if event.seq > cursor:
            continue
        events.append(event)
        if len(events) >= params.limit:
            break
    return EventListResult(events=events, cursor=cursor)


@handler("event.subscribe")
async def _handle_event_subscribe(
    ctx: RequestContext, params: EventSubscribeParams
) -> EventSubscribeResult:
    conn = ctx.connection
    if len(conn.subscriptions) >= MAX_SUBSCRIPTIONS:
        raise RpcError(
            "LIMIT", "too many subscriptions", what="subscriptions"
        )
    if params.cursor is None:
        cursor = int(await asyncio.to_thread(ctx.server.source.last_seq))
    else:
        cursor = params.cursor
    subscription = conn.next_subscription
    conn.next_subscription += 1
    filters = EventFilter(
        ticket_id=params.ticket_id,
        project_id=params.project_id,
        kinds=tuple(params.kinds) if params.kinds is not None else None,
    )
    task = asyncio.create_task(
        ctx.server._pump_subscription(conn, subscription, cursor, filters)
    )
    conn.subscriptions[subscription] = task
    return EventSubscribeResult(subscription=subscription, cursor=cursor)


@handler("event.unsubscribe")
async def _handle_event_unsubscribe(
    ctx: RequestContext, params: EventUnsubscribeParams
) -> EventUnsubscribeResult:
    task = ctx.connection.subscriptions.pop(params.subscription, None)
    if task is not None:
        task.cancel()
    return EventUnsubscribeResult()
