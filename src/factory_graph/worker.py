"""Claim tickets, run or resume the graph, and record the outcome."""
from __future__ import annotations

import os
import signal
import sqlite3
import threading
import time
import traceback
import unicodedata
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import app as app_module  # noqa: F401  (sets tracing off before langgraph)
from .app import App, AppError
from .config import Config, load, resolve_state_dir
from .contracts import Harness, Workspace, WorkspaceError
from .graph import (
    ProvidersUnavailable,
    build_graph,
    initial_state,
    outcome,
    pending_question,
    thread_config,
)
from .pipeline import Compiled
from .queue import Claim, StateError, Ticket, TicketQueue, state_init_lock

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command


def _valid_utf8(text: str) -> str:
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


def _safe_line(value: Any) -> str:
    text = _valid_utf8(str(value))
    out: list[str] = []
    for char in text:
        if char in "\n\t" or unicodedata.category(char) in ("Cc", "Cf", "Cs"):
            out.append(" ")
        else:
            out.append(char)
    return "".join(out)


class Terminated(BaseException):
    def __init__(self, signum: int, reason: str) -> None:
        super().__init__(reason)
        self.signum = signum
        self.reason = reason


def _raise_terminated(signum: int, _frame: Any) -> None:
    reason = "interrupted" if signum == signal.SIGINT else "terminated"
    raise Terminated(signum, reason)


@contextmanager
def signal_guard() -> Iterator[None]:
    old: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                old[sig] = signal.getsignal(sig)
                signal.signal(sig, _raise_terminated)
            except (ValueError, OSError):
                pass
    try:
        yield
    finally:
        for sig, handler in old.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


class Worker:
    def __init__(
        self,
        config: Config,
        state_dir: str | Path,
        *,
        harness: str | Harness | None = None,
        workspace: Workspace | None = None,
        checks: Any | None = None,
        app: App | None = None,
        queue: TicketQueue | None = None,
        env: Mapping[str, str] | None = None,
        poll_s: float = 5.0,
        clock: Any | None = None,
    ) -> None:
        self.config = config
        self.state_dir = Path(state_dir)
        self.poll_s = float(poll_s)
        if self.poll_s < 0:
            raise ValueError("poll interval must be non-negative")
        self._stop = False
        self._active_ws: Any = None
        self._active_compiled: Any = None
        self._active_config: Any = None
        self._active_result_value: Any = None
        # Set by supervise.py for tickets of a project; the defaults are the fixed graph of the CLI.
        self.pipeline: Compiled | None = None
        self.approval_required: Callable[[], bool] = lambda: False
        self.plan: Mapping[str, Any] | None = None
        if app is not None:
            self.app = app
            self.queue = (
                queue
                or getattr(app, "queue", None)
                or TicketQueue(
                    self.state_dir,
                    config.limits.followups_per_ticket,
                    config.limits.followup_depth,
                    crash_claims=config.limits.crash_claims,
                )
            )
        else:
            self.queue = queue or TicketQueue(
                self.state_dir,
                config.limits.followups_per_ticket,
                config.limits.followup_depth,
                crash_claims=config.limits.crash_claims,
            )
            self.app = App(
                config,
                self.state_dir,
                harness=harness,
                workspace=workspace,
                checks=checks,
                queue=self.queue,
                env=env,
                clock=clock,
            )

    # --- helpers ---------------------------------------------------------

    def _secure_active(self, ticket_id: str) -> None:
        ws = self._active_ws
        if ws is None:
            return
        try:
            moved = self.app.workspace.secure(ws)
        except Exception as exc:
            self._record_event(
                ticket_id, "secure_error", {"error": self._short_error(exc)},
            )
            return
        if isinstance(moved, str):
            moved_list = [moved]
        else:
            moved_list = [str(item) for item in (moved or ())]
        if moved_list:
            self._record_event(ticket_id, "secured", {"moved": moved_list})

    def _active_result(self) -> Any:
        if self._active_result_value is not None:
            return self._active_result_value
        compiled = self._active_compiled
        config = self._active_config
        if compiled is None or config is None:
            return None
        try:
            snapshot = compiled.get_state(config)
        except Exception:
            return None
        if snapshot is None:
            return None
        return self._result_from_values(snapshot.values)

    def _short_error(self, exc: BaseException) -> str:
        if isinstance(exc, (WorkspaceError, AppError)):
            raw = str(exc).strip() or "operation refused"
        else:
            raw = f"{type(exc).__name__}: {exc}"
        text = self.app.redact(raw)
        text = " ".join(text.split())
        return _valid_utf8(text or type(exc).__name__)[:500]

    def _write_log(self, ticket_id: str, traceback_text: str) -> None:
        try:
            logs_dir = self.state_dir / "logs"
            logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(logs_dir, 0o700)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            text = self.app.redact(traceback_text)
            name = f"{ticket_id}-{stamp}-{os.getpid()}.log"
            path = logs_dir / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(
                    fd, "w", encoding="utf-8", errors="backslashreplace",
                ) as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(path, 0o600)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
        except Exception:
            return

    def _record_event(self, ticket_id: str, kind: str, data: dict[str, Any]) -> None:
        try:
            self.queue.add_event(ticket_id, kind, data)
        except Exception:
            pass

    def _cancel_requested(self, ticket_id: str) -> bool:
        current = self.queue.get(ticket_id)
        return bool(current is not None and current.cancel_requested)

    def _sync_changes(self, ticket_id: str, values: Any) -> None:
        """Mark what the engine took in. Only after its checkpoint exists, so a crash in between
        repeats the marking and never the change."""
        taken = values.get("changes") if isinstance(values, Mapping) else None
        if not taken:
            return
        pending = {change.id for change in self.queue.pending_changes(ticket_id)}
        for effect in ("added", "reopened"):
            ids = [c["id"] for c in taken if c["effect"] == effect and c["id"] in pending]
            if ids:
                self.queue.mark_applied(ids, effect)

    def _spin_off(self, ticket_id: str) -> None:
        """What the user asked for too late for this ticket goes on as its own."""
        for change in self.queue.pending_changes(ticket_id):
            self.queue.add_change_ticket(ticket_id, change.id, change.text)

    @staticmethod
    def _result_from_values(values: Any) -> Any:
        if not isinstance(values, Mapping):
            return None
        result = values.get("result")
        runs = values.get("runs")
        clean_runs = (
            [dict(item) for item in runs if isinstance(item, dict)]
            if isinstance(runs, list) else None
        )
        if isinstance(result, dict):
            if clean_runs is not None and "runs" not in result:
                return {**dict(result), "runs": clean_runs}
            return dict(result)
        if clean_runs is not None:
            return {"runs": clean_runs}
        return None

    def _handle_unexpected(self, claim: Claim, exc: BaseException) -> None:
        tb = traceback.format_exc()
        if not tb or tb.strip() == "NoneType: None":
            tb = f"{type(exc).__name__}: {exc}"
        try:
            self._write_log(claim.ticket.id, tb)
        except Exception:
            pass
        self._secure_active(claim.ticket.id)
        try:
            error = self._short_error(exc)
        except Exception:
            error = type(exc).__name__
        try:
            claim.failed(error)
        except Exception:
            pass

    def _handle_unavailable(self, claim: Claim, exc: BaseException) -> None:
        current = self.queue.get(claim.ticket.id)
        self._secure_active(claim.ticket.id)
        if current is not None and current.cancel_requested:
            try:
                claim.cancelled()
            except StateError:
                pass
            return
        raw_reason = getattr(exc, "reason", None)
        if not isinstance(raw_reason, str) or not raw_reason.strip():
            raw_reason = str(exc)
        reason = _safe_line(self.app.redact(raw_reason)) or "all models are cooling down"
        permanent = bool(getattr(exc, "permanent", False))
        waits = current.waits if current is not None else claim.ticket.waits
        limit = self.config.limits.limit_waits
        try:
            print(
                f"[{_safe_line(claim.ticket.id)}] providers unavailable: {reason}",
                flush=True,
            )
        except Exception:
            pass
        if permanent or waits >= limit:
            if permanent:
                question_text = (
                    f"Providers are unavailable: {reason}. "
                    "Log in to the provider, then answer anything to retry, or "
                    "cancel the ticket. If you set an API key, restart the "
                    "worker before answering."
                )
            else:
                question_text = (
                    f"Providers are unavailable: {reason}. "
                    "You can answer anything to retry, or cancel the ticket."
                )
            question = {
                "interrupt_id": None,
                "kind": "providers_unavailable",
                "question": question_text,
                "context": {
                    "error": reason,
                    "waits": waits,
                    "limit": limit,
                    "permanent": permanent,
                },
            }
            state_result = self._active_result()
            try:
                claim.needs_you(
                    self.app.redact_obj(question),
                    result=self.app.redact_obj(state_result)
                    if state_result is not None else None,
                )
            except StateError:
                pass
            return
        release_reason = f"providers unavailable: {reason}"
        try:
            claim.release(
                release_reason,
                delay_s=float(self.config.harness.limit_cooldown_s),
                waited=True,
            )
        except StateError:
            pass

    def _release_interrupted(self, claim: Claim, reason: str) -> None:
        self._secure_active(claim.ticket.id)
        try:
            claim.release(reason)
        except StateError:
            pass

    # --- graph execution -------------------------------------------------

    @contextmanager
    def _checkpointer(self) -> Iterator[SqliteSaver]:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        db_path = self.state_dir / "checkpoints.db"
        conn: sqlite3.Connection | None = None
        try:
            with state_init_lock(self.state_dir):
                fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
                os.chmod(db_path, 0o600)
                conn = sqlite3.connect(
                    str(db_path), timeout=30.0, check_same_thread=False,
                )
                conn.execute("PRAGMA busy_timeout = 30000")
                row = conn.execute("PRAGMA journal_mode").fetchone()
                current = str(row[0]).lower() if row else ""
                if current != "wal":
                    conn.execute("PRAGMA journal_mode = WAL")
                saver = SqliteSaver(
                    conn, serde=JsonPlusSerializer(allowed_msgpack_modules=[]),
                )
                saver.setup()
            yield saver
        finally:
            if conn is not None:
                conn.close()
            for suffix in ("-wal", "-shm"):
                extra = self.state_dir / f"checkpoints.db{suffix}"
                if extra.exists():
                    try:
                        os.chmod(extra, 0o600)
                    except OSError:
                        pass

    def _print_progress(self, ticket_id: str, chunk: Any) -> None:
        if isinstance(chunk, dict):
            names = ", ".join(_safe_line(key) for key in chunk)
        else:
            names = type(chunk).__name__
        print(f"[{_safe_line(ticket_id)}] {_safe_line(names)}", flush=True)

    def _run_graph(
        self, compiled: Any, graph_input: Any, config: dict[str, Any], claim: Claim,
    ) -> bool:
        self._active_compiled = compiled
        self._active_config = config
        stream = compiled.stream(
            graph_input, config, stream_mode="updates", durability="sync",
        )
        try:
            for chunk in stream:
                self._print_progress(claim.ticket.id, chunk)
                for updates in chunk.values() if isinstance(chunk, dict) else ():
                    self._sync_changes(claim.ticket.id, updates)
                if self._cancel_requested(claim.ticket.id):
                    snapshot = compiled.get_state(config)
                    current_outcome = outcome(
                        snapshot.values if snapshot is not None else None,
                    )
                    if current_outcome is not None and current_outcome[0] == "integrated":
                        continue
                    self._secure_active(claim.ticket.id)
                    claim.cancelled()
                    return True
        except ProvidersUnavailable:
            try:
                snapshot = compiled.get_state(config)
                if snapshot is not None:
                    self._active_result_value = self._result_from_values(
                        snapshot.values,
                    )
            except Exception:
                pass
            raise
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        return False

    def _record_finished(
        self, claim: Claim, ws: Any, values: Mapping[str, Any],
    ) -> None:
        finished = outcome(values)
        if finished is None:
            self._secure_active(claim.ticket.id)
            try:
                claim.failed("graph finished without an outcome")
            except StateError:
                pass
            return
        kind, detail = finished
        if kind == "reported":
            self._record_report(claim, ws, values)
            return
        if kind != "integrated":
            self._secure_active(claim.ticket.id)
            reason = _safe_line(self.app.redact(str(detail)))
            state_result = self._result_from_values(values)
            try:
                claim.failed(
                    reason,
                    result=self.app.redact_obj(state_result)
                    if state_result is not None else None,
                )
            except Exception:
                pass
            return

        sha = str(detail)
        if not self.app.workspace.is_integrated(ws, sha):
            self._secure_active(claim.ticket.id)
            try:
                claim.failed(f"integration not confirmed for {sha}")
            except StateError:
                pass
            return
        result = values.get("result")
        if not isinstance(result, dict):
            result = {"status": "integrated", "sha": sha}
        self._spin_off(claim.ticket.id)
        try:
            claim.done(self.app.redact_obj(result))
        except StateError:
            return
        try:
            self.app.workspace.cleanup(ws, sha)
        except Exception as exc:
            self._record_event(
                claim.ticket.id, "cleanup_error", {"error": self._short_error(exc)},
            )

    def _record_report(self, claim: Claim, ws: Any, values: Mapping[str, Any]) -> None:
        """Research leaves an answer and no commit."""
        self._spin_off(claim.ticket.id)
        try:
            claim.done(self.app.redact_obj(values.get("result") or {"status": "reported"}))
        except StateError:
            return
        try:
            self.app.workspace.drop_unchanged(ws)
        except Exception as exc:
            self._record_event(
                claim.ticket.id, "cleanup_error", {"error": self._short_error(exc)},
            )

    def _initial_state(self, ticket: Ticket, generation: int) -> dict[str, Any]:
        state = initial_state(
            ticket.id,
            generation,
            ticket.title,
            ticket.details,
            ticket.repo or "",
            self.app.checks_for_ticket(ticket),
            kind=ticket.kind,
            template=ticket.template,
            priority=ticket.priority,
            assumptions=ticket.assumptions,
            plan=self.plan,
        )
        state["changes"] = [
            {"id": c.id, "text": c.text, "effect": c.effect}
            for c in self.queue.changes(ticket.id) if c.state == "applied"
        ]
        return state

    def _start_generation(
        self, compiled: Any, claim: Claim, ws: Any, ticket: Any, generation: int,
    ) -> None:
        if generation > 0:
            self.app.workspace.abort_merge(ws)
        if self._cancel_requested(ticket.id):
            self._secure_active(ticket.id)
            claim.cancelled()
            return
        config = thread_config(ticket.id, generation)
        self._active_config = config
        state = self._initial_state(ticket, generation)
        if self._run_graph(compiled, state, config, claim):
            return
        self._finish_from_snapshot(compiled, config, claim, ws)

    def _finish_from_snapshot(
        self, compiled: Any, config: dict[str, Any], claim: Claim, ws: Any,
    ) -> None:
        snapshot = compiled.get_state(config)
        values = snapshot.values if snapshot is not None else {}
        pending = pending_question(snapshot)
        if pending is not None:
            current = self.queue.get(claim.ticket.id)
            current_outcome = outcome(values)
            if (
                current is not None
                and current.cancel_requested
                and not (current_outcome is not None and current_outcome[0] == "integrated")
            ):
                self._secure_active(claim.ticket.id)
                try:
                    claim.cancelled()
                except StateError:
                    pass
                return
            self._secure_active(claim.ticket.id)
            state_result = self._result_from_values(values)
            try:
                claim.needs_you(
                    self.app.redact_obj(pending),
                    result=self.app.redact_obj(state_result)
                    if state_result is not None else None,
                )
            except StateError:
                pass
            return
        current = self.queue.get(claim.ticket.id)
        current_outcome = outcome(values)
        if (
            current is not None
            and current.cancel_requested
            and not (current_outcome is not None and current_outcome[0] == "integrated")
        ):
            self._secure_active(claim.ticket.id)
            try:
                claim.cancelled()
            except StateError:
                pass
            return
        next_nodes = tuple(getattr(snapshot, "next", None) or ())
        if current_outcome is None and not next_nodes:
            if current is not None and current.retry_requested:
                generation = claim.new_generation()
                self._start_generation(compiled, claim, ws, current, generation)
                return
        self._record_finished(claim, ws, values)

    def _process_claim(self, claim: Claim) -> None:
        ticket = claim.ticket
        ws = self.app.prepare_workspace(ticket.id, ticket.title, ticket.repo)
        self._active_ws = ws
        deps = self.app.graph_deps(ticket, approval_required=self.approval_required)
        # A run nobody finished belongs to a worker that died.
        self.app.recorder.interrupt_running(ticket.id)
        with self._checkpointer() as saver:
            compiled = build_graph(deps, saver, self.pipeline)
            self._active_compiled = compiled
            config = thread_config(ticket.id, ticket.generation)
            self._active_config = config
            snapshot = compiled.get_state(config)
            values = snapshot.values if snapshot is not None else {}
            self._sync_changes(ticket.id, values)

            if not values:
                self._start_generation(
                    compiled, claim, ws, ticket, ticket.generation,
                )
                return

            pending = pending_question(snapshot)
            if pending is not None:
                if self._cancel_requested(ticket.id):
                    self._secure_active(ticket.id)
                    claim.cancelled()
                    return
                current = self.queue.get(ticket.id) or ticket
                answer = current.answer
                if (
                    isinstance(answer, dict)
                    and answer.get("interrupt_id") == pending.get("interrupt_id")
                    and isinstance(answer.get("text"), str)
                ):
                    reply: Any = answer["text"]
                    if answer.get("decision"):
                        reply = {"decision": answer["decision"], "text": answer["text"]}
                    command = Command(resume={pending["interrupt_id"]: reply})
                    if self._run_graph(compiled, command, config, claim):
                        return
                    self._finish_from_snapshot(compiled, config, claim, ws)
                    return
                self._secure_active(ticket.id)
                state_result = self._result_from_values(values)
                claim.needs_you(
                    self.app.redact_obj(pending),
                    result=self.app.redact_obj(state_result)
                    if state_result is not None else None,
                )
                return

            finished = outcome(values)
            if finished is not None:
                landed = (
                    finished[0] == "integrated"
                    and self.app.workspace.is_integrated(ws, str(finished[1]))
                )
                current = self.queue.get(ticket.id) or ticket
                if not landed and current.retry_requested:
                    generation = claim.new_generation()
                    self._start_generation(compiled, claim, ws, current, generation)
                    return
                self._record_finished(claim, ws, values)
                return

            next_nodes = tuple(getattr(snapshot, "next", None) or ())
            if not next_nodes:
                current = self.queue.get(ticket.id) or ticket
                if current.retry_requested:
                    generation = claim.new_generation()
                    self._start_generation(compiled, claim, ws, current, generation)
                    return
                self._record_finished(claim, ws, values)
                return

            if self._cancel_requested(ticket.id):
                self._secure_active(ticket.id)
                claim.cancelled()
                return
            if self._run_graph(compiled, None, config, claim):
                return
            self._finish_from_snapshot(compiled, config, claim, ws)

    def _run_one(self) -> bool:
        claim = self.queue.claim()
        if claim is None:
            return False
        self.process(claim)
        return True

    def process(self, claim: Claim) -> None:
        """Run a claimed ticket until it is done, needs the user, or this process has to stop."""
        self._active_ws = None
        self._active_compiled = None
        self._active_config = None
        self._active_result_value = None
        try:
            with claim:
                try:
                    self._process_claim(claim)
                except ProvidersUnavailable as exc:
                    self._handle_unavailable(claim, exc)
                except Terminated as exc:
                    self._release_interrupted(claim, exc.reason)
                    self._stop = True
                except KeyboardInterrupt:
                    self._release_interrupted(claim, "interrupted")
                    self._stop = True
                except Exception as exc:
                    self._handle_unexpected(claim, exc)
                except BaseException:
                    self._secure_active(claim.ticket.id)
                    raise
                finally:
                    self.app.recorder.interrupt_running(claim.ticket.id)
        finally:
            self._active_ws = None
            self._active_compiled = None
            self._active_config = None
            self._active_result_value = None

    def run(self, mode: str = "forever", poll_s: float | None = None) -> int:
        if mode not in ("once", "drain", "forever"):
            raise ValueError(f"unknown run mode: {mode}")
        delay = self.poll_s if poll_s is None else float(poll_s)
        if delay < 0:
            raise ValueError("poll interval must be non-negative")
        self._stop = False
        preflight = getattr(self.app, "preflight", None)
        if callable(preflight):
            preflight()
        else:
            fallback_preflight = getattr(self.app, "preflight_sandbox", None)
            if callable(fallback_preflight):
                fallback_preflight()
        with signal_guard():
            try:
                if mode == "once":
                    self._run_one()
                elif mode == "drain":
                    while not self._stop and self._run_one():
                        pass
                else:
                    while not self._stop:
                        processed = self._run_one()
                        if not processed and not self._stop:
                            time.sleep(delay)
            except (Terminated, KeyboardInterrupt):
                self._stop = True
            finally:
                self.app.close()
        return 1 if self._stop else 0

    def run_once(self) -> int:
        return self.run("once")


def run(
    mode: str = "forever",
    config: Config | None = None,
    state_dir: str | Path | None = None,
    *,
    config_path: str | Path | None = None,
    harness: str | Harness | None = None,
    workspace: Workspace | None = None,
    checks: Any | None = None,
    poll_s: float = 5.0,
    env: Mapping[str, str] | None = None,
) -> int:
    if config is None:
        config = load(config_path, env)
    if state_dir is None:
        state_dir = resolve_state_dir(None, env)
    worker = Worker(
        config,
        state_dir,
        harness=harness,
        workspace=workspace,
        checks=checks,
        env=env,
        poll_s=poll_s,
    )
    return worker.run(mode, poll_s)
