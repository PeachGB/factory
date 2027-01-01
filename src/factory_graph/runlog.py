"""Run records, usage accounting and buffered events in queue.db."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .contracts import Progress
from .db import now as _now
from .harness.errors import utf8_safe
from .secrets import SecretStore

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 0.25
FLUSH_EVENTS = 50
MAX_RUN_LOG_EVENTS = 2000
TEXT_CAP = 4 * 1024
ARGS_CAP = 2 * 1024
RESULT_CAP = 4 * 1024
OUTPUT_CAP = 16 * 1024
DATA_CAP = 64 * 1024
_TRUNCATION_MARK = "\n[... truncated ...]\n"
_LOCK_TIMEOUT_MS = 30000

# An event of a ticket belongs to the ticket's project: clients subscribe by project.
_INSERT_EVENT = (
    "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
    "VALUES (?, COALESCE(?, (SELECT project_id FROM tickets WHERE id = ?)), ?, ?, ?, ?)"
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _size(text: str) -> int:
    return len(text.encode("utf-8", errors="backslashreplace"))


def _head(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _size(text) <= limit:
        return text
    marker = _TRUNCATION_MARK
    marker_size = _size(marker)
    if limit <= marker_size:
        return marker[:limit]
    keep = limit - marker_size
    raw = text.encode("utf-8", errors="backslashreplace")
    return raw[:keep].decode("utf-8", "ignore") + marker


def _middle(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _size(text) <= limit:
        return text
    marker = _TRUNCATION_MARK
    marker_size = _size(marker)
    if limit <= marker_size:
        return marker[:limit]
    keep = limit - marker_size
    head = (keep + 1) // 2
    tail = keep - head
    raw = text.encode("utf-8", errors="backslashreplace")
    head_text = raw[:head].decode("utf-8", "ignore")
    tail_text = raw[-tail:].decode("utf-8", "ignore") if tail else ""
    return head_text + marker + tail_text


def _map_strings(value: Any, cap: int) -> Any:
    if isinstance(value, str):
        return _head(value, cap)
    if isinstance(value, list):
        return [_map_strings(item, cap) for item in value]
    if isinstance(value, dict):
        return {key: _map_strings(item, cap) for key, item in value.items()}
    return value


def _cap_args(args: Any) -> dict[str, Any]:
    if not isinstance(args, Mapping):
        return {}
    value = dict(args)
    if _size(_json(value)) <= ARGS_CAP:
        return value
    low, high = 0, ARGS_CAP
    best: dict[str, Any] = {"truncated": True}
    while low <= high:
        mid = (low + high) // 2
        attempt = _map_strings(value, mid)
        if _size(_json(attempt)) <= ARGS_CAP:
            best = attempt
            low = mid + 1
        else:
            high = mid - 1
    return best if _size(_json(best)) <= ARGS_CAP else {"truncated": True}


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _usage_values(usage: Any) -> tuple[int, int, int] | None:
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        return (
            _int(usage.get("input_tokens")),
            _int(usage.get("output_tokens")),
            _int(usage.get("cache_read_tokens")),
        )
    return (
        _int(getattr(usage, "input_tokens", 0)),
        _int(getattr(usage, "output_tokens", 0)),
        _int(getattr(usage, "cache_read_tokens", 0)),
    )


class Recorder:
    """Writes runs, run usage and buffered events over its own SQLite connection."""

    def __init__(
        self, path: str | Path, secrets: SecretStore | None = None,
    ) -> None:
        self.path = Path(path)
        self._secrets = secrets if secrets is not None else SecretStore()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._buffer: list[tuple[str, str | None, str | None, int | None, str, str]] = []
        self._pending_usage: dict[tuple[int, str], list[int]] = {}
        self._deadline: float | None = None
        self._run_counts: dict[int, int] = {}
        self._limit_sent: set[int] = set()
        self._closed = False
        self._stopping = False
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=_LOCK_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout = {_LOCK_TIMEOUT_MS}")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._timer = threading.Thread(
            target=self._flush_loop,
            name=f"runlog-{self.path.name}",
            daemon=True,
        )
        self._timer.start()

    def __enter__(self) -> "Recorder":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _log_error(self, what: str) -> None:
        logger.exception("runlog: %s failed", what)

    def _flush_loop(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
                if not self._buffer and not self._pending_usage:
                    self._cond.wait()
                    continue
                deadline = self._deadline
                if deadline is None:
                    deadline = time.monotonic() + FLUSH_INTERVAL_S
                    self._deadline = deadline
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._cond.wait(remaining)
                    continue
                self._flush_locked()

    def _prepare_data(self, kind: str, data: Any) -> dict[str, Any]:
        raw = dict(data) if isinstance(data, Mapping) else {}
        redacted = utf8_safe(self._secrets.redact_obj(raw))
        if not isinstance(redacted, dict):
            redacted = {}
        if kind == "text" and isinstance(redacted.get("text"), str):
            redacted["text"] = _head(redacted["text"], TEXT_CAP)
        elif kind == "tool":
            if "args" in redacted:
                redacted["args"] = _cap_args(redacted.get("args"))
            if isinstance(redacted.get("result"), str):
                redacted["result"] = _middle(redacted["result"], RESULT_CAP)
        elif kind in ("checks", "try") and isinstance(redacted.get("output"), str):
            redacted["output"] = _middle(redacted["output"], OUTPUT_CAP)
        if _size(_json(redacted)) > DATA_CAP:
            return {"truncated": True}
        return redacted

    def _allow_run_log(self, run_id: int | None) -> bool | str:
        if run_id is None:
            return True
        if run_id not in self._run_counts:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE run_id = ? "
                "AND kind IN ('tool', 'text')",
                (run_id,),
            ).fetchone()
            self._run_counts[run_id] = int(row[0]) if row is not None else 0
        if self._run_counts[run_id] < MAX_RUN_LOG_EVENTS:
            self._run_counts[run_id] += 1
            return True
        if run_id not in self._limit_sent:
            self._limit_sent.add(run_id)
            return "limit"
        return False

    def _enqueue_locked(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        ticket_id: str | None,
        project_id: str | None,
        run_id: int | None,
    ) -> None:
        allowed = self._allow_run_log(run_id) if kind in ("tool", "text") else True
        if allowed is False:
            return
        if allowed == "limit":
            kind = "text"
            data = {"text": "[log limit reached]"}
        was_empty = not self._buffer
        self._buffer.append((
            _now(),
            project_id,
            ticket_id,
            run_id,
            kind,
            _json(data),
        ))
        if len(self._buffer) >= FLUSH_EVENTS:
            self._flush_locked()
        elif was_empty:
            self._deadline = time.monotonic() + FLUSH_INTERVAL_S
            self._cond.notify()

    def _flush_locked(self) -> None:
        events = self._buffer
        usage = self._pending_usage
        self._buffer = []
        self._pending_usage = {}
        self._deadline = None
        if not events and not usage:
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if events:
                self._conn.executemany(
                    _INSERT_EVENT,
                    [(at, project, ticket, ticket, run, kind, data) for at, project, ticket, run, kind, data in events],
                )
            for (run_id, model), values in usage.items():
                calls, input_tokens, output_tokens, cache_read_tokens = values
                self._conn.execute(
                    "INSERT INTO run_usage("
                    "run_id, model, calls, input_tokens, output_tokens, cache_read_tokens"
                    ") VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(run_id, model) DO UPDATE SET "
                    "calls = calls + excluded.calls, "
                    "input_tokens = input_tokens + excluded.input_tokens, "
                    "output_tokens = output_tokens + excluded.output_tokens, "
                    "cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens",
                    (run_id, model, calls, input_tokens, output_tokens, cache_read_tokens),
                )
            self._conn.execute("COMMIT")
        except BaseException as exc:
            try:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
            except Exception:
                pass
            if not isinstance(exc, Exception):
                raise
            self._log_error("flush")

    def flush(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._flush_locked()
            except Exception:
                self._log_error("flush")

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._stopping = True
            self._cond.notify_all()
        self._timer.join(timeout=2.0)
        with self._lock:
            try:
                self._flush_locked()
            except Exception:
                self._log_error("close")
            try:
                self._conn.close()
            except Exception:
                self._log_error("close")

    def _run_record(self, run_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        usage_rows = self._conn.execute(
            "SELECT model, calls, input_tokens, output_tokens, cache_read_tokens "
            "FROM run_usage WHERE run_id = ? ORDER BY model",
            (run_id,),
        ).fetchall()
        try:
            handovers = json.loads(row["handovers_json"] or "[]")
        except ValueError:
            handovers = []
        output = None
        if row["output_json"] is not None:
            try:
                output = json.loads(row["output_json"])
            except ValueError:
                output = None
        return {
            "id": row["id"],
            "node": row["node"],
            "agent": row["agent"],
            "role": row["role"],
            "round": row["round"],
            "tree": row["tree"],
            "state": row["state"],
            "resumes": row["resumes"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "model": row["model"],
            "handovers": handovers,
            "output": output,
            "error": row["error"],
            "usage": [
                {
                    "model": item["model"],
                    "calls": item["calls"],
                    "input_tokens": item["input_tokens"],
                    "output_tokens": item["output_tokens"],
                    "cache_read_tokens": item["cache_read_tokens"],
                }
                for item in usage_rows
            ],
        }

    def _insert_run_event(self, kind: str, run_id: int, ticket_id: str) -> None:
        record = self._run_record(run_id)
        if record is None:
            return
        data = self._prepare_data(kind, record)
        self._conn.execute(
            _INSERT_EVENT, (_now(), None, ticket_id, ticket_id, run_id, kind, _json(data)),
        )

    def run_started(
        self, *, key: str, ticket_id: str, generation: int, node: str,
        agent: str | None, role: str | None, round: int, tree: str | None,
    ) -> int:
        with self._lock:
            if self._closed:
                return 0
            try:
                self._flush_locked()
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT id FROM runs WHERE key = ?", (key,),
                ).fetchone()
                if row is None:
                    cursor = self._conn.execute(
                        "INSERT INTO runs("
                        "ticket_id, generation, key, node, agent, role, round, tree, "
                        "state, resumes, started_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 0, ?)",
                        (
                            ticket_id, generation, key, node, agent, role, round,
                            tree, _now(),
                        ),
                    )
                    run_id = int(cursor.lastrowid)
                else:
                    run_id = int(row["id"])
                    self._conn.execute(
                        "UPDATE runs SET ticket_id = ?, generation = ?, node = ?, "
                        "agent = ?, role = ?, round = ?, tree = COALESCE(?, tree), state = 'running', "
                        "resumes = resumes + 1, ended_at = NULL, model = NULL, "
                        "handovers_json = '[]', output_json = NULL, error = NULL "
                        "WHERE id = ?",
                        (
                            ticket_id, generation, node, agent, role, round, tree,
                            run_id,
                        ),
                    )
                self._insert_run_event("run_started", run_id, ticket_id)
                self._conn.execute("COMMIT")
                return run_id
            except BaseException as exc:
                try:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                if not isinstance(exc, Exception):
                    raise
                self._log_error("run_started")
                return 0

    def run_finished(
        self, key: str, *, state: str, model: str | None = None,
        handovers: Sequence[str] = (), output: Mapping[str, Any] | None = None,
        error: str | None = None, usage: Any = None,
    ) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._flush_locked()
                row = self._conn.execute(
                    "SELECT id, ticket_id FROM runs WHERE key = ?", (key,),
                ).fetchone()
                if row is None:
                    base = str(key).partition(".h")[0]
                    if base != key:
                        row = self._conn.execute(
                            "SELECT id, ticket_id FROM runs WHERE key = ?", (base,),
                        ).fetchone()
                if row is None:
                    logger.warning("runlog: finished unknown run %r", key)
                    return
                run_id = int(row["id"])
                ticket_id = str(row["ticket_id"])
                clean_model = (
                    utf8_safe(self._secrets.redact(str(model)))
                    if model is not None else None
                )
                clean_error = (
                    utf8_safe(self._secrets.redact(str(error)))
                    if error is not None else None
                )
                clean_handovers = utf8_safe(
                    self._secrets.redact_obj([str(item) for item in (handovers or ())])
                )
                clean_output = None
                if output is not None:
                    clean_output = utf8_safe(self._secrets.redact_obj(dict(output)))
                self._conn.execute("BEGIN IMMEDIATE")
                usage_count = self._conn.execute(
                    "SELECT COUNT(*) FROM run_usage WHERE run_id = ?", (run_id,),
                ).fetchone()[0]
                fallback = _usage_values(usage)
                if int(usage_count) == 0 and fallback is not None:
                    usage_model = clean_model or "unknown"
                    if isinstance(usage, Mapping) and not clean_model:
                        raw_model = usage.get("model")
                        if raw_model:
                            usage_model = utf8_safe(self._secrets.redact(str(raw_model)))
                    input_tokens, output_tokens, cache_read_tokens = fallback
                    self._conn.execute(
                        "INSERT INTO run_usage("
                        "run_id, model, calls, input_tokens, output_tokens, "
                        "cache_read_tokens"
                        ") VALUES (?, ?, 1, ?, ?, ?) "
                        "ON CONFLICT(run_id, model) DO UPDATE SET "
                        "calls = calls + excluded.calls, "
                        "input_tokens = input_tokens + excluded.input_tokens, "
                        "output_tokens = output_tokens + excluded.output_tokens, "
                        "cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens",
                        (
                            run_id, usage_model, input_tokens, output_tokens,
                            cache_read_tokens,
                        ),
                    )
                self._conn.execute(
                    "UPDATE runs SET state = ?, ended_at = ?, model = ?, "
                    "handovers_json = ?, output_json = ?, error = ? WHERE id = ?",
                    (
                        state,
                        _now(),
                        clean_model,
                        _json(clean_handovers),
                        _json(clean_output) if clean_output is not None else None,
                        clean_error,
                        run_id,
                    ),
                )
                self._insert_run_event("run_finished", run_id, ticket_id)
                self._conn.execute("COMMIT")
            except BaseException as exc:
                try:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                if not isinstance(exc, Exception):
                    raise
                self._log_error("run_finished")

    def progress(self, event: Progress) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                key = str(event.session_id).partition(".h")[0]
                row = self._conn.execute(
                    "SELECT id, ticket_id, state FROM runs WHERE key = ?", (key,),
                ).fetchone()
                if row is None:
                    logger.debug("runlog: progress for unknown run %r", key)
                    return
                run_id = int(row["id"])
                ticket_id = str(row["ticket_id"])
                data = self._prepare_data(event.kind, event.data)
                if event.kind == "model":
                    if row["state"] != "running":
                        return
                    model = data.get("model")
                    if not isinstance(model, str) or not model:
                        return
                    self._conn.execute(
                        "UPDATE runs SET model = ? WHERE id = ? AND state = 'running'",
                        (model, run_id),
                    )
                    self._enqueue_locked(
                        "run_model", {"model": model},
                        ticket_id=ticket_id, project_id=None, run_id=run_id,
                    )
                    return
                if event.kind == "tree":        # what the app shows as the ticket's diff while it runs
                    self._conn.execute(
                        "UPDATE runs SET tree = ? WHERE id = ? AND state = 'running'", (data.get("tree"), run_id),
                    )
                    return
                if event.kind == "usage":
                    model = str(data.get("model") or "unknown")
                    values = self._pending_usage.setdefault((run_id, model), [0, 0, 0, 0])
                    values[0] += 1
                    values[1] += _int(data.get("input_tokens"))
                    values[2] += _int(data.get("output_tokens"))
                    values[3] += _int(data.get("cache_read_tokens"))
                self._enqueue_locked(
                    event.kind, data,
                    ticket_id=ticket_id, project_id=None, run_id=run_id,
                )
            except Exception:
                self._log_error("progress")

    def event(
        self, kind: str, data: dict[str, Any], *, ticket_id: str | None = None,
        project_id: str | None = None, run_id: int | None = None,
    ) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                prepared = self._prepare_data(kind, data)
                if kind == "stage" and ticket_id is not None:
                    self._conn.execute(
                        "UPDATE tickets SET stage = ? WHERE id = ?", (str(data.get("node")), ticket_id),
                    )
                self._enqueue_locked(
                    kind, prepared,
                    ticket_id=ticket_id, project_id=project_id, run_id=run_id,
                )
            except Exception:
                self._log_error("event")

    def interrupt_running(self, ticket_id: str) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._flush_locked()
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "UPDATE runs SET state = 'interrupted', ended_at = ? "
                    "WHERE ticket_id = ? AND state = 'running'",
                    (_now(), ticket_id),
                )
                self._conn.execute("COMMIT")
            except BaseException as exc:
                try:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                if not isinstance(exc, Exception):
                    raise
                self._log_error("interrupt_running")
