"""Per-project ticket scheduler and job runner (ARCHITECTURE 1.2, 1.3, 3.10).

A scheduler pass is cheap: reaped exits update backoff/pause state, projects
are visited round-robin and at most one worker per project is live, and jobs
share the same process machinery with their own limit. Children are spawned
only from the main thread so PDEATHSIG is bound to the service process.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import proc
from .queue import TicketQueue

logger = logging.getLogger(__name__)

BACKOFF_DELAYS = (5.0, 30.0, 120.0)
CRASH_PAUSE_AFTER = 3
NOTHING_TO_CLAIM_DELAY_S = 1.0
INTERRUPT_GRACE_S = 15.0
JOB_LIMIT_S = 600.0
MAX_JOBS = 2
PASS_INTERVAL_S = 1.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class ProjectView:
    """What the scheduler needs to know about one project document."""

    id: str
    mode: str = "auto"
    repo: str = ""
    name: str = ""


def default_projects() -> list[ProjectView]:
    """The service wires this to project documents; until then it schedules none."""
    return []


@dataclass
class _Entry:
    kind: str
    item_id: str
    project_id: str
    proc: subprocess.Popen[bytes]
    started_at: str
    started_mono: float
    attempts_before: int = 0
    job_kind: str = ""
    kill_at: float | None = None
    timed_out: bool = False
    log_path: Path | None = None


def _fallback_supervised_argv(
    argv: Sequence[str], death_signal: int,
) -> list[str]:
    """Same launcher contract as proc.supervised_argv when that helper is absent."""
    launcher = (
        "import ctypes,os,signal,sys\n"
        f"ctypes.CDLL(None, use_errno=True).prctl(1, {int(death_signal)}, 0, 0, 0)\n"
        "if os.getppid() != int(sys.argv[1]): os._exit(125)\n"
        "try: os.execvpe(sys.argv[2], sys.argv[2:], os.environ)\n"
        "except OSError as e: sys.stderr.write("
        "f'cannot run {sys.argv[2]}: {e.strerror}\\n'); os._exit(127)\n"
    )
    return [
        sys.executable, "-I", "-S", "-c", launcher,
        str(os.getpid()), *[str(part) for part in argv],
    ]


def supervised_argv(
    argv: Sequence[str], death_signal: int = signal.SIGTERM,
) -> list[str]:
    """Use proc.supervised_argv when available, else the compatible launcher."""
    helper = getattr(proc, "supervised_argv", None)
    if callable(helper):
        return list(helper(argv, death_signal=death_signal))
    return _fallback_supervised_argv(argv, death_signal)


class Scheduler:
    """Run at most one worker per project and at most two jobs at a time."""

    def __init__(
        self,
        queue: TicketQueue,
        projects: Callable[[], list[ProjectView]] | None = None,
        max_parallel: Callable[[], int] | int | None = None,
        spawn_argv: Callable[[str], Sequence[str]] | None = None,
        *,
        job_argv: Callable[[str], Sequence[str]] | None = None,
        env: Mapping[str, str] | None = None,
        state_dir: str | Path | None = None,
        interval: float | None = None,
        backoff_delays: Sequence[float] | None = None,
        nothing_delay: float | None = None,
        interrupt_grace_s: float | None = None,
        job_limit_s: float | None = None,
        max_jobs: int = MAX_JOBS,
        settle: Callable[[], None] | None = None,
    ) -> None:
        """`settle` runs before each pass: it may put stopped tickets back in the queue."""
        self.queue = queue
        self._projects = projects or default_projects
        self._max_parallel = 2 if max_parallel is None else max_parallel
        self._spawn_argv = spawn_argv or (
            lambda ticket_id: [
                sys.executable, "-m", "factory_graph.cli",
                "run", "--ticket", ticket_id, "--supervised",
            ]
        )
        if job_argv is not None:
            self._job_argv = job_argv
        elif spawn_argv is not None:
            self._job_argv = spawn_argv
        else:
            self._job_argv = lambda job_id: [
                sys.executable, "-m", "factory_graph.cli",
                "job", "--id", job_id, "--supervised",
            ]
        self._env = env
        self.state_dir = Path(state_dir) if state_dir is not None else Path(queue.state_dir)
        self._interval = max(0.01, float(
            PASS_INTERVAL_S if interval is None else interval
        ))
        self._delays = tuple(
            float(value) for value in (
                BACKOFF_DELAYS if backoff_delays is None else backoff_delays
            )
        )
        self._nothing_delay = float(
            NOTHING_TO_CLAIM_DELAY_S if nothing_delay is None else nothing_delay
        )
        self._interrupt_grace_s = float(
            INTERRUPT_GRACE_S if interrupt_grace_s is None else interrupt_grace_s
        )
        self._job_limit_s = float(
            JOB_LIMIT_S if job_limit_s is None else job_limit_s
        )
        self._max_jobs = max(0, int(max_jobs))
        self._settle = settle

        self._workers: dict[str, _Entry] = {}
        self._jobs: dict[str, _Entry] = {}
        self._crash_counts: dict[str, int] = {}
        self._next_attempt: dict[str, float] = {}
        self._crash_paused: set[str] = set()
        self._rr_cursor = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._pending_kick = False
        self._stopped = False
        self._stopping = False

    # --- public controls -------------------------------------------------

    def kick(self) -> None:
        """Ask for a pass soon; safe from any thread."""
        self._pending_kick = True
        loop = self._loop
        wake = self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

    def running(self) -> list[dict[str, Any]]:
        """Live workers, in the shape system.status expects."""
        result: list[dict[str, Any]] = []
        for entry in list(self._workers.values()):
            if entry.proc.poll() is None:
                result.append({
                    "ticket_id": entry.item_id,
                    "project_id": entry.project_id,
                    "pid": entry.proc.pid,
                    "started_at": entry.started_at,
                })
        return result

    def running_jobs(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for entry in list(self._jobs.values()):
            if entry.proc.poll() is None:
                result.append({
                    "id": entry.item_id,
                    "kind": entry.job_kind,
                    "project_id": entry.project_id,
                    "pid": entry.proc.pid,
                    "started_at": entry.started_at,
                })
        return result

    def job_count(self) -> int:
        return len(self.running_jobs())

    def interrupt(self, ticket_id: str) -> bool:
        """SIGTERM the worker of a ticket; SIGKILL its group after the grace."""
        for entry in list(self._workers.values()):
            if entry.item_id != ticket_id:
                continue
            if entry.proc.poll() is not None:
                return False
            if entry.kill_at is None:
                try:
                    os.kill(entry.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return False
                entry.kill_at = time.monotonic() + self._interrupt_grace_s
            return True
        return False

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a queued or running job and signal its process."""
        row = self._job_row(job_id)
        if row is None or row["state"] in ("done", "failed", "cancelled"):
            return False
        self._mark_job_cancelled(job_id, row)
        entry = self._jobs.get(job_id)
        if entry is not None and entry.proc.poll() is None:
            if entry.kill_at is None:
                try:
                    os.kill(entry.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                entry.kill_at = time.monotonic() + self._interrupt_grace_s
        return True

    def stop(self, grace_s: float | None = None) -> None:
        """SIGTERM every worker and job, wait, then SIGKILL the rest."""
        self._stopping = True
        self._stopped = True
        grace = self._interrupt_grace_s if grace_s is None else max(0.0, float(grace_s))
        entries = list(self._workers.values()) + list(self._jobs.values())
        for entry in entries:
            if entry.proc.poll() is None:
                try:
                    os.kill(entry.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + grace
        while True:
            alive = [entry for entry in entries if entry.proc.poll() is None]
            if not alive:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
        for entry in entries:
            if entry.proc.poll() is None:
                self._kill_group(entry.proc)
        for entry in entries:
            try:
                entry.proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        self._workers.clear()
        self._jobs.clear()

    def pass_once(self) -> None:
        """One synchronous pass; callers run it on the main thread."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("workers must be spawned from the main thread")
        actions = self._maintain()
        self._spawn_actions(actions)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stopped = False
        if self._pending_kick:
            self._pending_kick = False
            self._wake.set()
        while not self._stopped:
            try:
                actions = await asyncio.to_thread(self._maintain)
            except Exception:
                logger.exception("scheduler pass failed")
                actions = []
            if not self._stopped and not self._stopping:
                self._spawn_actions(actions)
            if self._stopped:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            except TimeoutError:
                pass
            self._wake.clear()

    # --- pass internals --------------------------------------------------

    def _max_parallel_value(self) -> int:
        provider = self._max_parallel
        value = provider() if callable(provider) else provider
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 2

    def _project_locked(self, project_id: str) -> bool:
        try:
            with self.queue.project_lock(project_id):
                return False
        except BlockingIOError:
            return True

    def _maintain(self) -> list[tuple[str, ...]]:
        self._reap()
        self._enforce_deadlines()
        if self._stopping:
            return []
        if self._settle is not None:
            try:
                self._settle()
            except Exception:
                logger.exception("cannot look at the stopped tickets")
        actions: list[tuple[str, ...]] = []
        now_mono = time.monotonic()
        now_iso = _now()

        try:
            projects = list(self._projects() or [])
        except Exception:
            logger.exception("project provider failed")
            projects = []
        max_parallel = self._max_parallel_value()
        live_workers = len(self._workers)
        if live_workers < max_parallel and projects:
            count = len(projects)
            start = self._rr_cursor % count
            for offset in range(count):
                if live_workers >= max_parallel:
                    break
                index = (start + offset) % count
                project = projects[index]
                project_id = str(project.id)
                if project_id in self._workers:
                    continue
                if self._next_attempt.get(project_id, 0.0) > now_mono:
                    continue
                state = self.queue.project_state(project_id)
                if state.paused:
                    continue
                if project_id in self._crash_paused:
                    self._crash_paused.discard(project_id)
                    self._crash_counts.pop(project_id, None)
                    self._next_attempt.pop(project_id, None)
                if self._project_locked(project_id):
                    continue
                mode = getattr(project, "mode", "auto")
                if mode not in ("auto", "manual"):
                    mode = "auto"
                try:
                    ticket_id = self.queue.next_for(project_id, mode, now_iso)
                except Exception:
                    logger.exception("next_for failed for project %s", project_id)
                    continue
                if ticket_id is None:
                    continue
                ticket = self.queue.get(ticket_id)
                if ticket is None:
                    continue
                actions.append(("worker", ticket_id, project_id, str(ticket.attempts)))
                live_workers += 1
                self._rr_cursor = (index + 1) % count
                self._next_attempt.pop(project_id, None)

        slots = self._max_jobs - len(self._jobs)
        if slots > 0:
            for job in self._queued_jobs(slots):
                if not self._mark_job_running(job):
                    continue
                actions.append(("job", str(job["id"]), str(job["project_id"]), ""))
                slots -= 1
                if slots <= 0:
                    break
        return actions

    def _reap(self) -> None:
        for project_id, entry in list(self._workers.items()):
            returncode = entry.proc.poll()
            if returncode is None:
                continue
            del self._workers[project_id]
            if not self._stopping:
                self._worker_exited(project_id, entry, returncode)
        for job_id, entry in list(self._jobs.items()):
            returncode = entry.proc.poll()
            if returncode is None:
                continue
            del self._jobs[job_id]
            self._job_exited(entry, returncode)

    def _enforce_deadlines(self) -> None:
        now = time.monotonic()
        for entry in list(self._workers.values()) + list(self._jobs.values()):
            if entry.kill_at is not None and now >= entry.kill_at:
                if entry.proc.poll() is None:
                    self._kill_group(entry.proc)
                entry.kill_at = None
        for entry in list(self._jobs.values()):
            if entry.timed_out:
                continue
            if now - entry.started_mono >= self._job_limit_s:
                entry.timed_out = True
                if entry.proc.poll() is None:
                    self._kill_group(entry.proc)
                    entry.kill_at = None
                self._mark_job_timed_out(entry)

    def _worker_exited(self, project_id: str, entry: _Entry, returncode: int) -> None:
        self._record_no_claim(
            project_id, entry.item_id, entry.attempts_before, returncode,
        )

    def _record_no_claim(
        self, project_id: str, ticket_id: str, attempts_before: int,
        returncode: int,
    ) -> None:
        ticket = self.queue.get(ticket_id)
        claimed = ticket is not None and ticket.attempts > attempts_before
        if claimed or returncode == 0:
            self._crash_counts.pop(project_id, None)
            self._next_attempt.pop(project_id, None)
            return
        if returncode == 3:
            # Nothing to claim: a worker of an older service still holds the
            # project lock. Wait briefly without counting a crash.
            self._next_attempt[project_id] = time.monotonic() + self._nothing_delay
            return
        count = self._crash_counts.get(project_id, 0) + 1
        if count >= CRASH_PAUSE_AFTER:
            reason = (
                f"worker exited with code {returncode} without claiming "
                f"({count} times)"
            )
            self.queue.pause(project_id, reason)
            self._crash_paused.add(project_id)
            self._crash_counts.pop(project_id, None)
            self._next_attempt.pop(project_id, None)
            return
        self._crash_counts[project_id] = count
        delay = self._delays[min(count - 1, len(self._delays) - 1)] if self._delays else 0.0
        self._next_attempt[project_id] = time.monotonic() + delay

    def _job_row(self, job_id: str):
        with self.queue._connect() as conn:
            return conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,),
            ).fetchone()

    def _queued_jobs(self, limit: int):
        if limit <= 0:
            return []
        with self.queue._connect() as conn:
            return conn.execute(
                "SELECT * FROM jobs WHERE state = 'queued' "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (limit,),
            ).fetchall()

    def _mark_job_running(self, job) -> bool:
        job_id = str(job["id"])
        with self.queue._connect(immediate=True) as conn:
            cursor = conn.execute(
                "UPDATE jobs SET state = 'running', error = NULL, ended_at = NULL "
                "WHERE id = ? AND state = 'queued'",
                (job_id,),
            )
            if cursor.rowcount != 1:
                return False
            self.queue._append_event(
                conn, None, "job",
                {"id": job_id, "kind": job["kind"], "state": "running"},
                project_id=job["project_id"],
            )
        return True

    def _mark_job_cancelled(self, job_id: str, row) -> None:
        with self.queue._connect(immediate=True) as conn:
            cursor = conn.execute(
                "UPDATE jobs SET state = 'cancelled', ended_at = ? "
                "WHERE id = ? AND state IN ('queued', 'running')",
                (_now(), job_id),
            )
            if cursor.rowcount == 1:
                self.queue._append_event(
                    conn, None, "job",
                    {"id": job_id, "kind": row["kind"], "state": "cancelled"},
                    project_id=row["project_id"],
                )

    def _mark_job_timed_out(self, entry: _Entry) -> None:
        with self.queue._connect(immediate=True) as conn:
            cursor = conn.execute(
                "UPDATE jobs SET state = 'failed', error = ?, ended_at = ? "
                "WHERE id = ? AND state IN ('queued', 'running')",
                (
                    f"timed out after {int(self._job_limit_s)} s",
                    _now(), entry.item_id,
                ),
            )
            if cursor.rowcount == 1:
                self.queue._append_event(
                    conn, None, "job",
                    {"id": entry.item_id, "kind": entry.job_kind, "state": "failed"},
                    project_id=entry.project_id,
                )

    def _job_exited(self, entry: _Entry, returncode: int) -> None:
        with self.queue._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT state, kind, project_id FROM jobs WHERE id = ?",
                (entry.item_id,),
            ).fetchone()
            if row is None or row["state"] not in ("queued", "running"):
                return
            if self._stopping:
                error = "interrupted"
            else:
                error = f"job exited with code {returncode}"
            conn.execute(
                "UPDATE jobs SET state = 'failed', error = ?, ended_at = ? "
                "WHERE id = ? AND state IN ('queued', 'running')",
                (error, _now(), entry.item_id),
            )
            self.queue._append_event(
                conn, None, "job",
                {"id": entry.item_id, "kind": row["kind"], "state": "failed"},
                project_id=row["project_id"],
            )

    def _spawn_actions(self, actions: list[tuple[str, ...]]) -> None:
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("workers must be spawned from the main thread")
        for action in actions:
            if self._stopping:
                break
            if action[0] == "worker":
                _, ticket_id, project_id, attempts = action
                self._spawn_worker(ticket_id, project_id, int(attempts))
            elif action[0] == "job":
                _, job_id, project_id, _ = action
                self._spawn_job(job_id, project_id)

    def _popen(
        self, argv: Sequence[str], log_id: str,
    ) -> tuple[subprocess.Popen[bytes], Path]:
        logs = self.state_dir / "logs"
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(logs, 0o700)
        except OSError:
            pass
        log_path = logs / f"worker-{log_id}.log"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(log_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            log_file = os.fdopen(fd, "wb")
            fd = -1
            try:
                env = dict(os.environ if self._env is None else self._env)
                child_argv = supervised_argv(argv, signal.SIGTERM)
                proc_handle = subprocess.Popen(
                    child_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                    env=env,
                )
            finally:
                log_file.close()
        finally:
            if fd >= 0:
                os.close(fd)
        return proc_handle, log_path

    def _spawn_worker(self, ticket_id: str, project_id: str, attempts: int) -> None:
        if project_id in self._workers:
            return
        try:
            argv = list(self._spawn_argv(ticket_id))
            handle, log_path = self._popen(argv, ticket_id)
        except Exception as exc:
            logger.error("cannot spawn worker for %s: %s", ticket_id, exc)
            self._spawn_failed(project_id, ticket_id, attempts, 1)
            return
        self._workers[project_id] = _Entry(
            kind="worker",
            item_id=ticket_id,
            project_id=project_id,
            proc=handle,
            started_at=_now(),
            started_mono=time.monotonic(),
            attempts_before=attempts,
            log_path=log_path,
        )

    def _spawn_job(self, job_id: str, project_id: str) -> None:
        if job_id in self._jobs:
            return
        row = self._job_row(job_id)
        job_kind = str(row["kind"]) if row is not None else ""
        try:
            argv = list(self._job_argv(job_id))
            handle, log_path = self._popen(argv, job_id)
        except Exception as exc:
            logger.error("cannot spawn job %s: %s", job_id, exc)
            with self.queue._connect(immediate=True) as conn:
                conn.execute(
                    "UPDATE jobs SET state = 'failed', error = ?, ended_at = ? "
                    "WHERE id = ? AND state IN ('queued', 'running')",
                    (f"cannot start job: {exc}", _now(), job_id),
                )
            return
        self._jobs[job_id] = _Entry(
            kind="job",
            item_id=job_id,
            project_id=project_id,
            proc=handle,
            started_at=_now(),
            started_mono=time.monotonic(),
            job_kind=job_kind,
            log_path=log_path,
        )

    def _spawn_failed(
        self, project_id: str, ticket_id: str, attempts: int, returncode: int,
    ) -> None:
        self._record_no_claim(project_id, ticket_id, attempts, returncode)

    @staticmethod
    def _kill_group(proc_handle: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(proc_handle.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc_handle.kill()
            except OSError:
                pass
