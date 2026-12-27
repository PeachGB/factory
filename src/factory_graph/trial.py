"""Trying a result before approving it: a copy without .git, and the project's try command in the sandbox."""
from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .api.schema import ProjectDoc
from .config import Config
from .contracts import Access, WorkspaceError
from .gitflow import GitWorkspace, _remove_tree
from .integration import Integration
from .queue import Ticket, TicketQueue
from .sandbox import SandboxRunner

MAX_S = 30 * 60
KEEP_S = 7 * 24 * 3600
MAX_OUTPUT = 400_000
CHUNK = 8_000
FLUSH_S = 0.4


@dataclass
class _Running:
    project_id: str
    process: asyncio.subprocess.Process
    task: asyncio.Task[None]


class Busy(Exception):
    """Another try of the project is running."""


class Trials:
    """Lives in the service's loop: its processes die with it."""

    def __init__(
        self, state_dir: Path, integration: Integration, config: Callable[[], Config], queue: TicketQueue,
        *, max_s: float = MAX_S,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.integration = integration
        self.config = config
        self.queue = queue
        self.max_s = max_s
        self._running: dict[str, _Running] = {}
        self._starting: set[str] = set()
        self._starting_tickets: set[str] = set()

    def path(self, ticket_id: str) -> Path:
        return self.state_dir / "try" / ticket_id

    def _run_path(self, ticket_id: str) -> Path:
        return self.state_dir / "try-runs" / ticket_id

    async def start(self, ticket: Ticket, project: ProjectDoc, tree: str, *, run: bool) -> tuple[Path, bool]:
        if project.id in self._starting or (
            run and any(r.project_id == project.id for k, r in self._running.items() if k != ticket.id)
        ):
            raise Busy(project.id)
        self._starting.add(project.id)
        self._starting_tickets.add(ticket.id)
        try:
            await self.stop(ticket.id)
            await asyncio.to_thread(self.remove_old)
            path = await asyncio.to_thread(self._copy, ticket, tree, self.path(ticket.id))
            if run:
                run_path = await asyncio.to_thread(
                    self._copy, ticket, tree, self._run_path(ticket.id),
                )
                try:
                    await self._run(ticket.id, project, run_path)
                except BaseException:
                    await asyncio.to_thread(self._finish_run, run_path)
                    raise
            return path, run
        finally:
            self._starting.discard(project.id)
            self._starting_tickets.discard(ticket.id)

    def _copy(self, ticket: Ticket, tree: str, path: Path) -> Path:
        git = GitWorkspace(self.state_dir)
        info = git.prepared(ticket.id)
        if info is None:
            raise WorkspaceError("The ticket has no worktree.")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                _remove_tree(path)
            else:
                path.unlink(missing_ok=True)
        with git.export(info, tree) as exported:
            os.rename(exported, path)
        return path

    def _finish_run(self, path: Path) -> None:
        """Quarantine any .git the try command left behind, then remove the execution copy."""
        if not (path.exists() or path.is_symlink()):
            return
        if path.is_dir() and not path.is_symlink():
            try:
                GitWorkspace(self.state_dir).secure_directory(path)
            except Exception:
                pass
            _remove_tree(path)
        else:
            path.unlink(missing_ok=True)

    async def _run(self, ticket_id: str, project: ProjectDoc, path: Path) -> None:
        settings = replace(
            self.config().sandbox, network=project.try_network, extra_ro_paths=tuple(project.extra_ro_paths),
        )
        argv = SandboxRunner(settings, self.state_dir).argv(project.try_command or "", path, Access.WRITE)
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
        )
        self._event(ticket_id, {"state": "running"})
        self._running[ticket_id] = _Running(
            project.id, process, asyncio.create_task(self._watch(ticket_id, process)),
        )

    async def _watch(self, ticket_id: str, process: asyncio.subprocess.Process) -> None:
        """Send the output on in small batches until the process ends or its time is over."""
        assert process.stdout is not None
        deadline = time.monotonic() + self.max_s
        sent, state = 0, "ended"
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    state = "timeout"
                    break
                try:
                    chunk = await asyncio.wait_for(process.stdout.read(CHUNK), left)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                if sent < MAX_OUTPUT:
                    sent += len(chunk)
                    await asyncio.to_thread(
                        self._event, ticket_id, {"state": "running", "output": chunk.decode("utf-8", "replace")},
                    )
                    await asyncio.sleep(FLUSH_S)
        finally:
            _kill(process)
            code = await process.wait()
            await asyncio.to_thread(self._finish_run, self._run_path(ticket_id))
            self._running.pop(ticket_id, None)
            self._event(ticket_id, {"state": state, "exit_code": code})

    async def stop(self, ticket_id: str) -> None:
        running = self._running.get(ticket_id)
        if running is not None:
            _kill(running.process)
            await asyncio.wait([running.task])

    async def stop_all(self) -> None:
        for ticket_id in list(self._running):
            await self.stop(ticket_id)

    def remove_old(self) -> None:
        """Copies of tickets that are not waiting for an approval any more, and any older than a week."""
        root = self.state_dir / "try"
        for path in root.iterdir() if root.is_dir() else ():
            if path.name in self._running or path.name in self._starting_tickets:
                continue
            ticket = self.queue.get(path.name)
            waiting = ticket is not None and ticket.state in ("needs_you", "queued", "running")
            if not waiting or time.time() - path.lstat().st_mtime > KEEP_S:
                _remove_tree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
        runs = self.state_dir / "try-runs"
        for path in runs.iterdir() if runs.is_dir() else ():
            if path.name in self._running or path.name in self._starting_tickets:
                continue
            _remove_tree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)

    def _event(self, ticket_id: str, data: dict[str, Any]) -> None:
        with self.queue.transaction() as conn:
            self.queue.append_event(conn, ticket_id, "try", data)


def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
