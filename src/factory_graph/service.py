"""The factory-graph service process (ARCHITECTURE 1.1, 1.4, 2.4).

Start order matters: exclusive lock, config and key removal, database
migration, private socket, then scheduler, notice pump and retention.
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import signal
import sqlite3
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import config as config_module
from . import db, retention
from .api.schema import Event as ApiEvent
from .api.server import EventFilter, RpcServer
from .core import Core
from .harness.errors import utf8_safe
from .queue import TicketQueue
from .scheduler import ProjectView, Scheduler

logger = logging.getLogger(__name__)

RETENTION_INTERVAL_S = 24 * 60 * 60
POLL_INTERVAL_S = 0.2


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def default_socket_path(env: Mapping[str, str] | None = None) -> Path:
    """$XDG_RUNTIME_DIR/factory-graph/api.sock. Refuse when there is no private runtime dir."""
    source = os.environ if env is None else env
    runtime = source.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise config_module.ConfigError(
            "XDG_RUNTIME_DIR is not set; cannot choose a private socket path (pass --socket explicitly)"
        )
    if not os.path.isabs(runtime):
        raise config_module.ConfigError(
            "XDG_RUNTIME_DIR must be an absolute path for the private socket directory"
        )
    return Path(runtime) / "factory-graph" / "api.sock"


def _scrub_environment(config: config_module.Config) -> None:
    """Remove configured key variables and make ~/.local/bin reachable."""
    names = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}
    for provider in config.providers.values():
        name = getattr(provider, "api_key_env", None)
        if name:
            names.add(str(name))
    for name in names:
        os.environ.pop(name, None)
    local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
    if os.path.isdir(local_bin):
        current = os.environ.get("PATH", "")
        entries = current.split(":") if current else []
        if local_bin not in entries:
            os.environ["PATH"] = local_bin + (":" + current if current else "")


class _SignalingQueue(TicketQueue):
    """TicketQueue that pokes the event source after every committed write."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._signal_callback: Callable[[], None] | None = None
        super().__init__(*args, **kwargs)

    def set_signal_callback(self, callback: Callable[[], None]) -> None:
        self._signal_callback = callback

    @contextmanager
    def _connect(self, *, immediate: bool = False):
        with super()._connect(immediate=immediate) as conn:
            yield conn
        if immediate and self._signal_callback is not None:
            try:
                self._signal_callback()
            except Exception:
                pass


class QueueEventSource:
    """EventSource over queue.db with one shared data_version watcher."""

    def __init__(self, queue: TicketQueue, *, poll_interval: float = POLL_INTERVAL_S) -> None:
        self.queue = queue
        self.poll_interval = max(0.01, float(poll_interval))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changed: asyncio.Event | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._conn: sqlite3.Connection | None = None
        self._reading = threading.Lock()    # a cancelled read goes on in its thread
        self._version: int | None = None
        self._pending_kick = False
        self._closed = False

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._changed = asyncio.Event()
        if self._pending_kick:
            self._pending_kick = False
            self._changed.set()

    def notify(self) -> None:
        """Signal an in-process write; safe from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed() or self._changed is None:
            self._pending_kick = True
            return
        try:
            loop.call_soon_threadsafe(self._signal)
        except RuntimeError:
            self._pending_kick = True

    def _signal(self) -> None:
        if self._changed is not None:
            self._changed.set()

    def read(self, after: int, limit: int, filters: EventFilter) -> list[ApiEvent]:
        rows = self.queue.read_events(
            after=after,
            limit=limit,
            ticket_id=filters.ticket_id,
            project_id=filters.project_id,
            run_id=filters.run_id,
            kinds=filters.kinds,
            before=filters.before,
            latest=filters.latest,
        )
        events: list[ApiEvent] = []
        for row in rows:
            data = row.data if isinstance(row.data, dict) else {"value": row.data}
            data = utf8_safe(data)
            try:
                events.append(ApiEvent(
                    seq=row.seq,
                    at=utf8_safe(row.at),
                    project_id=utf8_safe(row.project_id),
                    ticket_id=utf8_safe(row.ticket_id),
                    run_id=row.run_id,
                    kind=utf8_safe(row.kind),
                    data=data,
                ))
            except ValidationError:
                # One legacy event kind outside the API enum must not break a batch.
                logger.debug("skipping event seq=%s with invalid shape", row.seq)
        return events

    def last_seq(self) -> int:
        return self.queue.last_seq()

    async def wait_change(self, seen: int) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self.attach(loop)
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._watch())
        while True:
            event = self._changed
            if event is None:
                event = asyncio.Event()
                self._changed = event
            seq = await asyncio.to_thread(self.last_seq)
            if seq > seen:
                return
            try:
                await asyncio.wait_for(event.wait(), timeout=0.5)
            except TimeoutError:
                pass
            if self._changed is event:
                self._changed = asyncio.Event()

    def _open_read(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.queue.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _read_version(self) -> int | None:
        with self._reading:
            if self._conn is None:
                return None
            row = self._conn.execute("PRAGMA data_version").fetchone()
        return int(row[0]) if row else None

    async def _watch(self) -> None:
        try:
            self._conn = await asyncio.to_thread(self._open_read)
            self._version = await asyncio.to_thread(self._read_version)
            while not self._closed:
                await asyncio.sleep(self.poll_interval)
                if self._closed:
                    break
                version = await asyncio.to_thread(self._read_version)
                if version != self._version:
                    self._version = version
                    self._signal()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("event watcher failed")
        finally:
            with self._reading:             # closing it under a read ends the whole process
                conn, self._conn = self._conn, None
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    async def close(self) -> None:
        self._closed = True
        watcher, self._watcher = self._watcher, None
        if watcher is not None and not watcher.done():
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):
                pass
        self._loop = None


class Service:
    """Owns the service lifecycle; the handlers work with its Core."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        state_dir: str | Path | None = None,
        socket_path: str | Path | None = None,
        harness: str | None = None,
        *,
        spawn_argv: Callable[[str], list[str]] | None = None,
        job_argv: Callable[[str], list[str]] | None = None,
        projects: Callable[[], list[ProjectView]] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._given_config = config_path
        self._config_arg = config_path
        self._state_arg = state_dir
        self.config_path = config_module.resolve_config_path(config_path, os.environ)
        self.state_dir = config_module.resolve_state_dir(state_dir, os.environ)
        self.config_dir = self.config_path.parent
        self.socket_path = (
            Path(socket_path) if socket_path is not None
            else default_socket_path(os.environ)
        )
        self.harness = harness
        self._spawn_argv = spawn_argv
        self._job_argv = job_argv
        self._projects = self._project_views if projects is None else projects
        self._env = env
        self._lock_fd: int | None = None
        self._server: RpcServer | None = None
        self._scheduler: Scheduler | None = None
        self._events: QueueEventSource | None = None
        self._pump: Any = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._old_signals: dict[int, Any] = {}
        self._shutting_down = False
        self.context: Core | None = None

    # --- what the scheduler and the notices ask --------------------------

    def _project_views(self) -> list[ProjectView]:
        assert self.context is not None
        return [
            ProjectView(id=stored.doc.id, mode=stored.doc.mode, repo=stored.doc.repo, name=stored.doc.name)
            for stored in self.context.projects.list()
        ]

    def _notify_clients(self) -> int:
        """Clients that show notices themselves."""
        server = self._server
        if server is None:
            return 0
        return sum(1 for conn in list(server._connections) if conn.hello_done and conn.notify)

    # --- lifecycle -------------------------------------------------------

    def _acquire_lock(self) -> bool:
        locks = self.state_dir / "locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(locks, 0o700)
        lock_path = locks / "service.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.set_inheritable(fd, False)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            print(
                f"factory-graph: service already running; {lock_path} is locked",
                file=sys.stderr,
                flush=True,
            )
            return False
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _mark_running_jobs_failed(self, queue: TicketQueue) -> None:
        stamp = _now()
        with queue._connect(immediate=True) as conn:
            rows = conn.execute(
                "SELECT id, kind, project_id FROM jobs WHERE state = 'running'",
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE jobs SET state = 'failed', error = ?, ended_at = ? "
                    "WHERE id = ? AND state = 'running'",
                    ("interrupted", stamp, row["id"]),
                )
                queue._append_event(
                    conn, None, "job",
                    {"id": row["id"], "kind": row["kind"], "state": "failed"},
                    project_id=row["project_id"],
                )

    def _global_options(self) -> list[str]:
        options: list[str] = []
        if self._config_arg is not None:
            options += ["--config", str(self._config_arg)]
        if self._state_arg is not None:
            options += ["--state-dir", str(self._state_arg)]
        if self.harness is not None:
            options += ["--harness", self.harness]
        return options

    def _worker_argv(self, ticket_id: str) -> list[str]:
        return [
            sys.executable, "-m", "factory_graph.cli",
            "run", "--ticket", ticket_id, "--supervised",
            *self._global_options(),
        ]

    def _job_argv_builder(self, job_id: str) -> list[str]:
        return [
            sys.executable, "-m", "factory_graph.cli",
            "job", "--id", job_id, "--supervised",
            *self._global_options(),
        ]

    def _project_name(self, project_id: str) -> str:
        try:
            views = self._projects() or []
        except Exception:
            return project_id
        for view in views:
            if str(view.id) == project_id:
                return str(view.name or view.id)
        return project_id

    def _install_signals(self) -> None:
        loop = self._loop
        if loop is None:
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self._old_signals[sig] = signal.getsignal(sig)
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError, ValueError):
                try:
                    signal.signal(sig, lambda *_args: self.request_stop())
                except (ValueError, OSError):
                    pass

    def _restore_signals(self) -> None:
        loop = self._loop
        for sig, old in list(self._old_signals.items()):
            if loop is not None:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass
        self._old_signals.clear()

    def request_stop(self) -> None:
        loop = self._loop
        event = self._stop_event
        if loop is None or event is None:
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass

    async def start(self) -> int:
        """Steps 1 to 5 of section 1.1. Returns 0 when running, else the exit code."""
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        success = False
        try:
            # 1. single instance lock
            if not self._acquire_lock():
                return 4
            # 2. config, sandbox refusal, key removal, PATH
            try:
                config = config_module.load(self._given_config, os.environ)
            except config_module.ConfigError as exc:
                print(f"factory-graph: {exc}", file=sys.stderr, flush=True)
                return 1
            if config.sandbox.mode == "off":
                print(
                    'factory-graph: the service refuses [sandbox] mode = "off"',
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            _scrub_environment(config)
            # 3. migrate queue.db and fail jobs left running
            try:
                queue = _SignalingQueue(
                    self.state_dir,
                    config.limits.followups_per_ticket,
                    config.limits.followup_depth,
                    crash_claims=config.limits.crash_claims,
                    subtickets_per_split=config.limits.subtickets_per_split,
                    tickets_per_plan=config.limits.tickets_per_plan,
                    split_depth=config.limits.split_depth,
                )
                self._mark_running_jobs_failed(queue)
            except (db.DatabaseError, sqlite3.Error, OSError) as exc:
                print(
                    f"factory-graph: cannot open state database: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            events = QueueEventSource(queue)
            events.attach(self._loop)
            queue.set_signal_callback(events.notify)
            context = Core(
                queue, config, config_path=self._given_config, state_dir=self.state_dir,
                on_config=_scrub_environment,
            )
            scheduler = Scheduler(
                queue,
                self._projects,
                (lambda: context.config.service.max_parallel),
                self._spawn_argv or self._worker_argv,
                job_argv=self._job_argv or self._job_argv_builder,
                env=self._env,
                state_dir=self.state_dir,
                settle=context.stops.settle,
            )
            context.scheduler = scheduler
            server = RpcServer(self.socket_path, source=events, context=context)
            self.context = context
            self._events = events
            self._scheduler = scheduler
            self._server = server
            # 4. stale socket, private bind and listen
            start_cursor = int(await asyncio.to_thread(queue.last_seq))
            try:
                if os.path.lexists(self.socket_path):
                    os.unlink(self.socket_path)
                await server.start()
            except OSError as exc:
                print(
                    f"factory-graph: cannot listen on {self.socket_path}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            # 5. scheduler, notice pump, retention
            from . import language as language_module
            from . import notify as notify_module

            pump = notify_module.NoticePump(
                queue,
                events,
                config_provider=lambda: context.config,
                notify_clients=self._notify_clients,
                project_name=self._project_name,
                start_cursor=start_cursor,
                on_change=scheduler.kick,
                env=self._env,
                language_provider=lambda: language_module.read_language(context.config_dir, self._env),
                calls=context.stops.calls,
            )
            self._pump = pump
            self._install_signals()
            scheduler_task = asyncio.create_task(scheduler.run(), name="scheduler")
            pump_task = asyncio.create_task(pump.run(), name="notices")
            retention_task = asyncio.create_task(
                retention.retention_loop(
                    self.state_dir,
                    lambda: context.config.service.event_days,
                    interval_s=RETENTION_INTERVAL_S,
                ),
                name="retention",
            )
            self._tasks = [scheduler_task, pump_task, retention_task]
            success = True
            return 0
        finally:
            if not success:
                await self._cleanup_failed_start()

    async def _cleanup_failed_start(self) -> None:
        had_lock = self._lock_fd is not None
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()
        self._restore_signals()
        if self._pump is not None:
            try:
                await self._pump.close()
            except Exception:
                pass
        if self._events is not None:
            try:
                await self._events.close()
            except Exception:
                pass
        if self._server is not None:
            try:
                await self._server.close()
            except Exception:
                pass
        if had_lock:
            try:
                if os.path.lexists(self.socket_path):
                    os.unlink(self.socket_path)
            except OSError:
                pass
        self._release_lock()

    async def shutdown(self) -> int:
        if self._shutting_down:
            return 0
        self._shutting_down = True
        server = self._server
        # Stop accepting new connections first.
        if server is not None:
            raw = getattr(server, "_server", None)
            if raw is not None:
                try:
                    raw.close()
                except Exception:
                    pass
        scheduler = self._scheduler
        if scheduler is not None:
            try:
                await asyncio.to_thread(scheduler.stop)
            except Exception:
                logger.exception("scheduler stop failed")
        if self.context is not None:
            await self.context.trials.stop_all()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()
        if self._pump is not None:
            try:
                await self._pump.close()
            except Exception:
                pass
        if server is not None:
            try:
                await server.close()
            except Exception:
                pass
        try:
            if os.path.lexists(self.socket_path):
                os.unlink(self.socket_path)
        except OSError:
            pass
        if self._events is not None:
            try:
                await self._events.close()
            except Exception:
                pass
        self._restore_signals()
        self._release_lock()
        return 0

    async def run(self) -> int:
        code = await self.start()
        if code != 0:
            return code
        assert self._stop_event is not None
        await self._stop_event.wait()
        return await self.shutdown()


def serve(
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    socket_path: str | Path | None = None,
    harness: str | None = None,
) -> int:
    """Entry point used by ``factory-graph serve``."""
    try:
        service = Service(
            config_path=config_path,
            state_dir=state_dir,
            socket_path=socket_path,
            harness=harness,
        )
    except config_module.ConfigError as exc:
        print(f"factory-graph: {exc}", file=sys.stderr, flush=True)
        return 1
    return asyncio.run(service.run())
