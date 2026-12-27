"""SQLite ticket queue with kernel-backed claims."""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

PRIORITIES = ("high", "normal", "low")
STATES = ("queued", "running", "needs_you", "failed", "done", "cancelled")
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
_LOCK_TIMEOUT_MS = 30000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    repo TEXT,
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('high', 'normal', 'low')),
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'needs_you', 'failed', 'done', 'cancelled')),
    checks_json TEXT NOT NULL DEFAULT '[]',
    parent_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    dedupe_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    question_json TEXT,
    answer_json TEXT,
    error TEXT,
    result_json TEXT,
    generation INTEGER NOT NULL DEFAULT 0,
    crashes INTEGER NOT NULL DEFAULT 0,
    waits INTEGER NOT NULL DEFAULT 0,
    not_before TEXT,
    retry_requested INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS events (
    ticket_id TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_parent_dedupe
    ON tickets(parent_id, dedupe_key)
    WHERE parent_id IS NOT NULL AND dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_events_ticket ON events(ticket_id);
"""

_FIELD_COLUMNS = {
    "title", "details", "repo", "priority", "checks_json", "parent_id", "depth",
    "dedupe_key", "created_at", "updated_at", "attempts", "cancel_requested",
    "question_json", "answer_json", "error", "result_json",
    "generation", "crashes", "waits", "not_before", "retry_requested",
}
_JSON_FIELDS = {
    "checks": "checks_json",
    "question": "question_json",
    "answer": "answer_json",
    "result": "result_json",
}


class StateError(Exception):
    """The ticket is not in a state that allows the requested change."""


@dataclass(frozen=True)
class Ticket:
    id: str
    title: str
    details: str
    repo: str | None
    priority: str
    state: str
    checks: list[str]
    parent_id: str | None
    depth: int
    dedupe_key: str | None
    created_at: str
    updated_at: str
    attempts: int
    cancel_requested: bool
    question: dict[str, Any] | None
    answer: dict[str, Any] | None
    error: str | None
    result: dict[str, Any] | None
    generation: int
    crashes: int
    waits: int
    not_before: str | None
    retry_requested: bool = False

    def __str__(self) -> str:
        return self.id


@dataclass(frozen=True)
class Event:
    ticket_id: str
    at: str
    kind: str
    data: Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _loads(raw: str | None) -> Any:
    return None if raw is None else json.loads(raw)


def _ticket_id(value: str | Ticket) -> str:
    return value.id if isinstance(value, Ticket) else value


@contextmanager
def state_init_lock(state_dir: str | Path) -> Iterator[None]:
    """Serialize schema and journal-mode initialization across processes."""
    root = Path(state_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    locks = root / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    os.chmod(locks, 0o700)
    lock_path = locks / "init.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(fd, False)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


class TicketQueue:
    """One SQLite database plus per-ticket advisory lock files."""

    def __init__(
        self,
        state_dir: str | Path,
        followups_per_ticket: int = 5,
        followup_depth: int = 1,
        crash_claims: int = 3,
    ) -> None:
        if followups_per_ticket < 0 or followup_depth < 0 or crash_claims < 0:
            raise ValueError("queue limits must be non-negative")
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.locks_dir = self.state_dir / "locks"
        self.locks_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.locks_dir, 0o700)
        self.db_path = self.state_dir / "queue.db"
        self.followups_per_ticket = followups_per_ticket
        self.followup_depth = followup_depth
        self.crash_claims = crash_claims
        self._crashed: list[str] = []
        self._crashed_lock = threading.Lock()
        self._init_db()

    def _prepare_db_file(self) -> None:
        fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.db_path, 0o600)

    def _init_db(self) -> None:
        with state_init_lock(self.state_dir):
            self._prepare_db_file()
            conn = self._open()
            try:
                conn.execute(f"PRAGMA busy_timeout = {_LOCK_TIMEOUT_MS}")
                row = conn.execute("PRAGMA journal_mode").fetchone()
                current = str(row[0]).lower() if row else ""
                if current != "wal":
                    conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(_SCHEMA)
                columns = {
                    str(row[1])
                    for row in conn.execute("PRAGMA table_info(tickets)").fetchall()
                }
                if "retry_requested" not in columns:
                    conn.execute(
                        "ALTER TABLE tickets ADD COLUMN retry_requested "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
            finally:
                conn.close()
            os.chmod(self.db_path, 0o600)
            for suffix in ("-wal", "-shm"):
                extra = self.state_dir / f"queue.db{suffix}"
                if extra.exists():
                    os.chmod(extra, 0o600)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=_LOCK_TIMEOUT_MS / 1000, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_LOCK_TIMEOUT_MS}")
        return conn

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if immediate and conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if immediate and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _row_to_ticket(self, row: sqlite3.Row) -> Ticket:
        return Ticket(
            id=row["id"],
            title=row["title"],
            details=row["details"],
            repo=row["repo"],
            priority=row["priority"],
            state=row["state"],
            checks=json.loads(row["checks_json"]),
            parent_id=row["parent_id"],
            depth=row["depth"],
            dedupe_key=row["dedupe_key"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            attempts=row["attempts"],
            cancel_requested=bool(row["cancel_requested"]),
            question=_loads(row["question_json"]),
            answer=_loads(row["answer_json"]),
            error=row["error"],
            result=_loads(row["result_json"]),
            generation=row["generation"],
            crashes=row["crashes"],
            waits=row["waits"],
            not_before=row["not_before"],
            retry_requested=bool(row["retry_requested"]),
        )

    def _transition(
        self,
        ticket_id: str,
        from_states: Iterable[str] | str,
        to_state: str,
        *,
        conn: sqlite3.Connection | None = None,
        **fields: Any,
    ) -> None:
        if conn is None:
            with self._connect(immediate=True) as own_conn:
                self._transition(ticket_id, from_states, to_state, conn=own_conn, **fields)
            return
        if isinstance(from_states, str):
            allowed = (from_states,)
        else:
            allowed = tuple(from_states)
        assignments = ["state = ?", "updated_at = ?"]
        values: list[Any] = [to_state, _now()]
        for key, value in fields.items():
            column = _JSON_FIELDS.get(key, key)
            if column not in _FIELD_COLUMNS:
                raise ValueError(f"unknown ticket field: {key}")
            if column == "updated_at":
                continue
            if key in _JSON_FIELDS:
                value = None if value is None else _dumps(value)
            elif key in ("cancel_requested", "retry_requested"):
                value = int(bool(value))
            assignments.append(f"{column} = ?")
            values.append(value)
        placeholders = ", ".join("?" for _ in allowed)
        sql = (
            f"UPDATE tickets SET {', '.join(assignments)} "
            f"WHERE id = ? AND state IN ({placeholders})"
        )
        values.append(ticket_id)
        values.extend(allowed)
        cursor = conn.execute(sql, values)
        if cursor.rowcount != 1:
            raise StateError(
                f"ticket {ticket_id}: cannot transition from {allowed} to {to_state}",
            )

    def _append_event(
        self,
        conn: sqlite3.Connection,
        ticket_id: str,
        kind: str,
        data: Any | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO events(ticket_id, at, kind, data) VALUES (?, ?, ?, ?)",
            (ticket_id, _now(), kind, _dumps(data if data is not None else {})),
        )

    def _get_on(self, conn: sqlite3.Connection, ticket_id: str) -> Ticket | None:
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return None if row is None else self._row_to_ticket(row)

    def _new_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(100):
            candidate = "t-" + secrets.token_hex(4)
            exists = conn.execute(
                "SELECT 1 FROM tickets WHERE id = ?", (candidate,),
            ).fetchone()
            if exists is None:
                return candidate
        raise RuntimeError("could not allocate a unique ticket id")

    def _try_lock(self, ticket_id: str) -> int | None:
        lock_path = self.locks_dir / f"{ticket_id}.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.set_inheritable(fd, False)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    def claim(self) -> Claim | None:
        """Return a Claim for the first claimable ticket, or None."""
        lock_fd: int | None = None
        try:
            with self._connect(immediate=True) as conn:
                now = _now()
                rows = conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE (state = 'queued' AND (not_before IS NULL OR not_before <= ?))
                       OR state = 'running'
                    ORDER BY CASE priority
                                 WHEN 'high' THEN 0
                                 WHEN 'normal' THEN 1
                                 WHEN 'low' THEN 2
                                 ELSE 3
                             END,
                             created_at ASC, rowid ASC
                    """,
                    (now,),
                ).fetchall()
                claimed: Ticket | None = None
                for row in rows:
                    fd = self._try_lock(row["id"])
                    if fd is None:
                        continue
                    lock_fd = fd
                    crashes = row["crashes"]
                    reclaimed = row["state"] == "running"
                    if reclaimed:
                        crashes += 1
                        if crashes >= self.crash_claims:
                            try:
                                self._transition(
                                    row["id"], ("running",), "failed", conn=conn,
                                    crashes=crashes, not_before=None,
                                    error="worker crash limit exceeded",
                                )
                                self._append_event(
                                    conn, row["id"], "failed",
                                    {"error": "worker crash limit exceeded", "crashes": crashes},
                                )
                                with self._crashed_lock:
                                    self._crashed.append(row["id"])
                            except BaseException:
                                os.close(lock_fd)
                                lock_fd = None
                                raise
                            os.close(lock_fd)
                            lock_fd = None
                            continue
                    attempts = row["attempts"] + 1
                    try:
                        self._transition(
                            row["id"], ("queued", "running"), "running",
                            conn=conn, attempts=attempts, crashes=crashes,
                            not_before=None,
                        )
                        self._append_event(
                            conn, row["id"], "claimed",
                            {"attempt": attempts, "reclaimed": reclaimed},
                        )
                    except BaseException:
                        os.close(lock_fd)
                        lock_fd = None
                        raise
                    fetched = conn.execute(
                        "SELECT * FROM tickets WHERE id = ?", (row["id"],),
                    ).fetchone()
                    claimed = self._row_to_ticket(fetched)
                    break
            if claimed is None:
                return None
            return Claim(self, claimed, lock_fd)
        except BaseException:
            if lock_fd is not None:
                os.close(lock_fd)
            raise

    def add(
        self,
        title: str,
        details: str = "",
        repo: str | None = None,
        priority: str = "normal",
        checks: Sequence[str] | None = None,
    ) -> Ticket:
        if priority not in PRIORITIES:
            raise ValueError(f"unknown priority: {priority}")
        if repo is not None:
            repo = str(repo)
        now = _now()
        checks_list = list(checks or [])
        with self._connect(immediate=True) as conn:
            ticket_id = self._new_id(conn)
            conn.execute(
                """
                INSERT INTO tickets(
                    id, title, details, repo, priority, state, checks_json,
                    parent_id, depth, dedupe_key, created_at, updated_at,
                    attempts, cancel_requested, question_json, answer_json,
                    error, result_json
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, NULL, 0, NULL, ?, ?, 0, 0,
                          NULL, NULL, NULL, NULL)
                """,
                (
                    ticket_id, title, details, repo, priority,
                    _dumps(checks_list), now, now,
                ),
            )
            self._append_event(conn, ticket_id, "created", {"priority": priority})
            created = self._get_on(conn, ticket_id)
        assert created is not None
        return created

    def add_followup(
        self, parent: str | Ticket, key: str, title: str, details: str = "",
    ) -> str:
        if not key:
            raise ValueError("follow-up key must not be empty")
        parent = _ticket_id(parent)
        with self._connect(immediate=True) as conn:
            parent_row = conn.execute(
                "SELECT * FROM tickets WHERE id = ?", (parent,),
            ).fetchone()
            if parent_row is None:
                raise ValueError(f"unknown parent ticket: {parent}")
            existing = conn.execute(
                "SELECT id FROM tickets WHERE parent_id = ? AND dedupe_key = ?",
                (parent, key),
            ).fetchone()
            if existing is not None:
                return existing["id"]
            depth = parent_row["depth"] + 1
            if depth > self.followup_depth:
                raise ValueError(
                    f"follow-up depth {depth} exceeds limit {self.followup_depth}",
                )
            count = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE parent_id = ?", (parent,),
            ).fetchone()[0]
            if count >= self.followups_per_ticket:
                raise ValueError(
                    f"follow-up limit {self.followups_per_ticket} reached for {parent}",
                )
            ticket_id = self._new_id(conn)
            now = _now()
            conn.execute(
                """
                INSERT INTO tickets(
                    id, title, details, repo, priority, state, checks_json,
                    parent_id, depth, dedupe_key, created_at, updated_at,
                    attempts, cancel_requested, question_json, answer_json,
                    error, result_json
                ) VALUES (?, ?, ?, ?, 'low', 'queued', ?, ?, ?, ?, ?, ?, 0, 0,
                          NULL, NULL, NULL, NULL)
                """,
                (
                    ticket_id, title, details, parent_row["repo"],
                    parent_row["checks_json"], parent, depth, key, now, now,
                ),
            )
            self._append_event(
                conn, ticket_id, "created",
                {"parent_id": parent, "key": key, "priority": "low"},
            )
            return ticket_id

    def _mutate(self, ticket_id: str, from_states: Iterable[str], to_state: str,
                event_kind: str, event_data: dict[str, Any] | None = None,
                **fields: Any) -> Ticket:
        with self._connect(immediate=True) as conn:
            if self._get_on(conn, ticket_id) is None:
                raise StateError(f"ticket not found: {ticket_id}")
            self._transition(
                ticket_id, from_states, to_state, conn=conn, **fields,
            )
            self._append_event(conn, ticket_id, event_kind, event_data)
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def answer(self, ticket_id: str | Ticket, text: str) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            if ticket.state != "needs_you":
                raise StateError(
                    f"ticket {ticket_id}: answer requires state 'needs_you', got "
                    f"{ticket.state}",
                )
            question = ticket.question if isinstance(ticket.question, dict) else {}
            answer = {"interrupt_id": question.get("interrupt_id"), "text": text}
            self._transition(
                ticket_id, ("needs_you",), "queued", conn=conn,
                answer=answer, error=None, cancel_requested=False,
                crashes=0, waits=0, not_before=None,
            )
            self._append_event(
                conn, ticket_id, "answered", {"interrupt_id": answer["interrupt_id"]},
            )
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def retry(self, ticket_id: str | Ticket) -> Ticket:
        return self._mutate(
            _ticket_id(ticket_id), ("failed", "cancelled"), "queued", "retried",
            error=None, cancel_requested=False, result=None,
            crashes=0, waits=0, not_before=None, retry_requested=True,
        )

    def cancel(self, ticket_id: str | Ticket) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            if ticket.state in ("queued", "needs_you", "failed"):
                self._transition(
                    ticket_id, (ticket.state,), "cancelled", conn=conn,
                    cancel_requested=False,
                )
                self._append_event(conn, ticket_id, "cancelled")
            elif ticket.state == "running":
                self._transition(
                    ticket_id, ("running",), "running", conn=conn,
                    cancel_requested=True,
                )
                self._append_event(conn, ticket_id, "cancel_requested")
            else:
                raise StateError(
                    f"ticket {ticket_id}: cannot cancel from state '{ticket.state}'",
                )
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def set_priority(self, ticket_id: str | Ticket, priority: str) -> Ticket:
        if priority not in PRIORITIES:
            raise ValueError(f"unknown priority: {priority}")
        return self._mutate(
            _ticket_id(ticket_id), ("queued",), "queued", "priority", {"priority": priority},
            priority=priority,
        )

    def take_crashed(self) -> list[str]:
        """Ticket ids that claim() just failed because the worker crash limit was reached."""
        with self._crashed_lock:
            items = list(self._crashed)
            self._crashed.clear()
            return items

    def add_warning(self, ticket_id: str | Ticket, warning: str) -> Ticket | None:
        """Add a warning to the ticket without changing its state: question context or error."""
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                return None
            if ticket.state == "needs_you" and isinstance(ticket.question, dict):
                question = dict(ticket.question)
                context = dict(question.get("context") or {})
                existing = context.get("warning")
                if isinstance(existing, str) and existing:
                    if warning not in existing:
                        context["warning"] = f"{existing} {warning}"
                else:
                    context["warning"] = warning
                question["context"] = context
                conn.execute(
                    "UPDATE tickets SET question_json = ?, updated_at = ? WHERE id = ?",
                    (_dumps(question), _now(), ticket_id),
                )
            else:
                existing = ticket.error or ""
                new_error = (
                    existing if warning in existing
                    else f"{existing} {warning}".strip()
                )
                conn.execute(
                    "UPDATE tickets SET error = ?, updated_at = ? WHERE id = ?",
                    (new_error, _now(), ticket_id),
                )
            updated = self._get_on(conn, ticket_id)
        return updated

    def get(self, ticket_id: str | Ticket) -> Ticket | None:
        with self._connect() as conn:
            return self._get_on(conn, _ticket_id(ticket_id))

    def list(self, state: str | None = None) -> list[Ticket]:
        if state is not None and state not in STATES:
            raise ValueError(f"unknown state: {state}")
        sql = """
            SELECT * FROM tickets
            {where}
            ORDER BY CASE priority
                         WHEN 'high' THEN 0
                         WHEN 'normal' THEN 1
                         WHEN 'low' THEN 2
                         ELSE 3
                     END,
                     created_at ASC, rowid ASC
        """
        with self._connect() as conn:
            if state is None:
                rows = conn.execute(sql.format(where="")).fetchall()
            else:
                rows = conn.execute(
                    sql.format(where="WHERE state = ?"), (state,),
                ).fetchall()
            return [self._row_to_ticket(row) for row in rows]

    def events(self, ticket_id: str | Ticket) -> list[Event]:
        ticket_id = _ticket_id(ticket_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ticket_id, at, kind, data FROM events "
                "WHERE ticket_id = ? ORDER BY rowid ASC",
                (ticket_id,),
            ).fetchall()
            return [
                Event(
                    ticket_id=row["ticket_id"],
                    at=row["at"],
                    kind=row["kind"],
                    data=json.loads(row["data"]),
                )
                for row in rows
            ]

    def add_event(self, ticket_id: str | Ticket, kind: str, data: Any | None = None) -> None:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            self._append_event(conn, ticket_id, kind, data)


class Claim:
    """A held ticket lock. Finish with one closing method before leaving."""

    def __init__(self, queue: TicketQueue, ticket: Ticket, lock_fd: int) -> None:
        self._queue = queue
        self._ticket = ticket
        self._lock_fd: int | None = lock_fd
        self._finished = False

    @property
    def ticket(self) -> Ticket:
        return self._ticket

    @property
    def id(self) -> str:
        return self._ticket.id

    def _ensure_active(self) -> None:
        if self._lock_fd is None or self._finished:
            raise StateError("claim is closed")

    def _finish(
        self, to_state: str, event_kind: str,
        event_data: dict[str, Any] | None = None, **fields: Any,
    ) -> None:
        self._ensure_active()
        with self._queue._connect(immediate=True) as conn:
            self._queue._transition(
                self._ticket.id, ("running",), to_state, conn=conn, **fields,
            )
            self._queue._append_event(conn, self._ticket.id, event_kind, event_data)
            updated = self._queue._get_on(conn, self._ticket.id)
        self._finished = True
        if updated is not None:
            self._ticket = updated

    def done(self, result: Any) -> None:
        self._finish(
            "done", "done", {"result": result}, result=result, error=None,
            crashes=0, waits=0, retry_requested=False,
        )

    def needs_you(self, question: dict[str, Any], result: Any = None) -> None:
        self._finish(
            "needs_you", "needs_you", {"question": question},
            question=question, answer=None, error=None, crashes=0, waits=0,
            result=result, retry_requested=False,
        )

    def failed(self, error: str, result: Any = None) -> None:
        self._finish(
            "failed", "failed", {"error": error}, error=str(error), result=result,
            crashes=0, waits=0, retry_requested=False,
        )

    def release(self, reason: str = "", delay_s: float = 0, waited: bool = False) -> None:
        if delay_s < 0:
            raise ValueError("delay_s must be non-negative")
        not_before = None
        if delay_s > 0:
            moment = datetime.now(timezone.utc) + timedelta(seconds=delay_s)
            not_before = moment.isoformat(timespec="microseconds")
        waits = self._ticket.waits + 1 if waited else 0
        self._finish(
            "queued", "released",
            {"reason": reason, "delay_s": delay_s, "waited": waited},
            error=None, crashes=0, waits=waits, not_before=not_before,
        )

    def cancelled(self) -> None:
        self._finish(
            "cancelled", "cancelled", {}, error=None, result=None,
            crashes=0, waits=0, retry_requested=False,
        )

    def new_generation(self) -> int:
        """Increment the generation while the claim is held."""
        self._ensure_active()
        with self._queue._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE id = ?", (self._ticket.id,),
            ).fetchone()
            if row is None:
                raise StateError(f"ticket {self._ticket.id}: not found")
            generation = row["generation"] + 1
            self._queue._transition(
                self._ticket.id, ("running",), "running", conn=conn,
                generation=generation, retry_requested=False,
            )
            self._queue._append_event(
                conn, self._ticket.id, "new_generation", {"generation": generation},
            )
            updated = self._queue._get_on(conn, self._ticket.id)
        self._ticket = updated if updated is not None else self._ticket
        return generation

    def __enter__(self) -> Claim:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if not self._finished and self._lock_fd is not None:
                try:
                    self._finish(
                        "failed", "failed", {"error": "worker error"},
                        error="worker error", result=None, crashes=0, waits=0,
                        retry_requested=False,
                    )
                except StateError:
                    pass
            elif self._finished:
                pass
        finally:
            self._finished = True
            if self._lock_fd is not None:
                fd = self._lock_fd
                self._lock_fd = None
                os.close(fd)
        return False
