"""SQLite ticket queue with kernel-backed claims."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from .db import connect as _db_connect, now as _now, open as _db_open, state_init_lock

PRIORITIES = ("high", "normal", "low")
SAME_TITLE = 0.6            # how much of the words of two titles is the same, for one follow-up to stand for both
_SMALL_WORDS = frozenset(
    "a an and as at by for from in into is it its not of on only or that the to when where with "
    "al con cuando de del donde el en es la las lo los no o para por que se si sin solo su un una y".split()
)


def _title_words(title: str) -> set[str]:
    return set(re.findall(r"\w+", title.lower())) - _SMALL_WORDS


STATES = ("queued", "running", "needs_you", "failed", "done", "cancelled", "split")
KINDS = ("work", "research", "merge", "plan")
TEMPLATES = ("free", "feature", "bug", "refactor", "research", "plan")
STARTS = ("auto", "now", "hold")
CHANGE_EFFECTS = ("added", "reopened", "new_ticket")
MERGE_STATES = ("preparing", "ready", "merged", "stale", "discarded")
_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
_LOCK_TIMEOUT_MS = 30000


class CrashStop(Enum):
    STOP = "crash-stop"


CRASH_STOP = CrashStop.STOP          # claim(stop_on_crash=True) hit the crash limit

_FIELD_COLUMNS = {
    "title", "details", "repo", "project_id", "priority", "checks_json",
    "parent_id", "depth", "dedupe_key", "created_at", "updated_at", "attempts",
    "cancel_requested", "question_json", "answer_json", "error", "result_json",
    "generation", "crashes", "waits", "not_before", "retry_requested",
    "kind", "template", "fields_json", "assumptions_json", "start",
    "pipeline_hash", "stage", "client_key", "phase",
}
_JSON_FIELDS = {
    "checks": "checks_json",
    "question": "question_json",
    "answer": "answer_json",
    "result": "result_json",
    "fields": "fields_json",
    "assumptions": "assumptions_json",
}
_ORDER_BY = """
    ORDER BY CASE priority
                 WHEN 'high' THEN 0
                 WHEN 'normal' THEN 1
                 WHEN 'low' THEN 2
                 ELSE 3
             END,
             created_at ASC, rowid ASC
"""
_ORDER_BY_DESC = """
    ORDER BY CASE priority
                 WHEN 'high' THEN 0
                 WHEN 'normal' THEN 1
                 WHEN 'low' THEN 2
                 ELSE 3
             END DESC,
             created_at DESC, rowid DESC
"""
_RANK_SQL = (
    "CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 "
    "WHEN 'low' THEN 2 ELSE 3 END"
)


class StateError(Exception):
    """The ticket is not in a state that allows the requested change."""


class ConflictError(StateError):
    """The ticket is waiting on a different question than the one being answered."""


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
    project_id: str | None = None
    kind: str = "work"
    template: str = "free"
    fields: dict[str, Any] = field(default_factory=dict)
    assumptions: list[str] = field(default_factory=list)
    start: str = "auto"
    pipeline_hash: str | None = None
    stage: str | None = None
    client_key: str | None = None
    phase: str = "work"

    def __str__(self) -> str:
        return self.id


@dataclass(frozen=True)
class Event:
    seq: int
    at: str
    project_id: str | None
    ticket_id: str | None
    run_id: int | None
    kind: str
    data: Any


@dataclass(frozen=True)
class Change:
    id: int
    ticket_id: str
    text: str
    state: str
    effect: str | None
    new_ticket_id: str | None
    created_at: str
    applied_at: str | None


@dataclass(frozen=True)
class ProjectState:
    project_id: str
    paused: bool
    pause_reason: str | None = None


@dataclass(frozen=True)
class Merge:
    ticket_id: str
    project_id: str
    target_branch: str
    target_sha: str
    integration_sha: str
    merge_sha: str | None
    state: str
    updated_at: str


@dataclass(frozen=True)
class Source:
    name: str
    sha: str
    inside: str | None = None       # the earlier branch of the list that already contains this one


@dataclass(frozen=True)
class BranchMerge:
    ticket_id: str
    project_id: str
    target_branch: str
    target_sha: str
    start_sha: str
    sources: tuple[Source, ...]
    merge_sha: str | None
    state: str
    updated_at: str


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _loads(raw: str | None) -> Any:
    return None if raw is None else json.loads(raw)


def _ticket_id(value: str | Ticket) -> str:
    return value.id if isinstance(value, Ticket) else value


class TicketQueue:
    """One SQLite database plus per-ticket advisory lock files."""

    def __init__(
        self,
        state_dir: str | Path,
        followups_per_ticket: int = 5,
        followup_depth: int = 1,
        crash_claims: int = 3,
        subtickets_per_split: int = 4,
        tickets_per_plan: int = 20,
        split_depth: int = 2,
    ) -> None:
        if (
            followups_per_ticket < 0 or followup_depth < 0 or crash_claims < 0
            or subtickets_per_split < 0 or split_depth < 0
        ):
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
        self.subtickets_per_split = subtickets_per_split
        self.tickets_per_plan = tickets_per_plan
        self.split_depth = split_depth
        self._init_db()

    def _init_db(self) -> None:
        conn = _db_open(self.db_path)
        conn.close()

    def _open(self) -> sqlite3.Connection:
        return _db_connect(self.db_path)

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
            project_id=row["project_id"],
            kind="plan" if row["plan"] else row["kind"],
            template="plan" if row["plan"] else row["template"],
            fields=json.loads(row["fields_json"]),
            assumptions=json.loads(row["assumptions_json"]),
            start=row["start"],
            pipeline_hash=row["pipeline_hash"],
            stage=row["stage"],
            client_key=row["client_key"],
            phase=row["phase"],
        )

    def _row_to_event(self, row: sqlite3.Row) -> Event:
        return Event(
            seq=row["seq"],
            at=row["at"],
            project_id=row["project_id"],
            ticket_id=row["ticket_id"],
            run_id=row["run_id"],
            kind=row["kind"],
            data=json.loads(row["data"]),
        )

    def _row_to_change(self, row: sqlite3.Row) -> Change:
        return Change(
            id=row["id"],
            ticket_id=row["ticket_id"],
            text=row["text"],
            state=row["state"],
            effect=row["effect"],
            new_ticket_id=row["new_ticket_id"],
            created_at=row["created_at"],
            applied_at=row["applied_at"],
        )

    def _row_to_merge(self, row: sqlite3.Row) -> Merge:
        return Merge(
            ticket_id=row["ticket_id"],
            project_id=row["project_id"],
            target_branch=row["target_branch"],
            target_sha=row["target_sha"],
            integration_sha=row["integration_sha"],
            merge_sha=row["merge_sha"],
            state=row["state"],
            updated_at=row["updated_at"],
        )

    def _row_to_branch_merge(self, row: sqlite3.Row) -> BranchMerge:
        sources = tuple(
            Source(name=item["name"], sha=item["sha"], inside=item.get("inside"))
            for item in json.loads(row["sources_json"])
        )
        return BranchMerge(
            ticket_id=row["ticket_id"],
            project_id=row["project_id"],
            target_branch=row["target_branch"],
            target_sha=row["target_sha"],
            start_sha=row["start_sha"],
            sources=sources,
            merge_sha=row["merge_sha"],
            state=row["state"],
            updated_at=row["updated_at"],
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
        ticket_id: str | None,
        kind: str,
        data: Any | None = None,
        *,
        project_id: str | None = None,
        run_id: int | None = None,
    ) -> int:
        if project_id is None and ticket_id is not None:
            row = conn.execute(
                "SELECT project_id FROM tickets WHERE id = ?", (ticket_id,),
            ).fetchone()
            if row is not None:
                project_id = row["project_id"]
        cursor = conn.execute(
            """
            INSERT INTO events(at, project_id, ticket_id, run_id, kind, data)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _now(), project_id, ticket_id, run_id, kind,
                _dumps(data if data is not None else {}),
            ),
        )
        return int(cursor.lastrowid)

    def transaction(self, *, immediate: bool = True) -> AbstractContextManager[sqlite3.Connection]:
        """One connection to queue.db for the modules that keep other tables in it."""
        return self._connect(immediate=immediate)

    def append_event(
        self, conn: sqlite3.Connection, ticket_id: str | None, kind: str, data: Any = None, *,
        project_id: str | None = None,
    ) -> int:
        """An event in the caller's transaction."""
        return self._append_event(conn, ticket_id, kind, data, project_id=project_id)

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

    @contextmanager
    def ticket_lock(self, ticket_id: str | Ticket) -> Iterator[bool]:
        """Hold the ticket lock if it is free; yields False when another worker holds it."""
        fd = self._try_lock(_ticket_id(ticket_id))
        try:
            yield fd is not None
        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def project_lock(self, project_id: str) -> Iterator[None]:
        """Non-blocking per-project worker lock; raises BlockingIOError when busy."""
        lock_path = self.locks_dir / f"project-{project_id}.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.set_inheritable(fd, False)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BlockingIOError(
                    f"project {project_id} is locked by another worker",
                ) from exc
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)

    def claim(
        self, ticket_id: str | None = None, *, stop_on_crash: bool = False,
    ) -> Claim | CrashStop | None:
        """Return a Claim for the first claimable ticket (or that id), or None.

        With stop_on_crash, a ticket that just hit the crash limit ends the scan and
        returns CRASH_STOP so the caller can secure its worktree, then claim again.
        """
        lock_fd: int | None = None
        try:
            with self._connect(immediate=True) as conn:
                now = _now()
                if ticket_id is None:
                    rows = conn.execute(
                        f"""
                        SELECT * FROM tickets
                        WHERE start != 'hold'
                          AND project_id IS NULL
                          AND ((state = 'queued'
                                AND (not_before IS NULL OR not_before <= ?))
                               OR state = 'running')
                        {_ORDER_BY}
                        """,
                        (now,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT * FROM tickets
                        WHERE id = ?
                          AND ((state = 'queued'
                                AND (not_before IS NULL OR not_before <= ?))
                               OR state = 'running')
                        {_ORDER_BY}
                        """,
                        (ticket_id, now),
                    ).fetchall()
                claimed: Ticket | None = None
                crash_stopped = False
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
                                    start="auto",
                                    error="worker crash limit exceeded",
                                )
                                self._append_event(
                                    conn, row["id"], "failed",
                                    {"error": "worker crash limit exceeded", "crashes": crashes},
                                )
                                self._append_event(
                                    conn, row["id"], "needs_secure",
                                    {"error": "worker crash limit exceeded"},
                                )
                                conn.execute(
                                    "UPDATE runs SET state = 'interrupted', ended_at = ? "
                                    "WHERE ticket_id = ? AND state = 'running'",
                                    (_now(), row["id"]),
                                )
                            except BaseException:
                                os.close(lock_fd)
                                lock_fd = None
                                raise
                            os.close(lock_fd)
                            lock_fd = None
                            if stop_on_crash:
                                crash_stopped = True
                                break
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
                return CRASH_STOP if crash_stopped else None
            return Claim(self, claimed, lock_fd)
        except BaseException:
            if lock_fd is not None:
                os.close(lock_fd)
            raise

    def _insert_ticket(
        self,
        conn: sqlite3.Connection,
        *,
        title: str,
        details: str,
        repo: str | None,
        priority: str,
        checks: Sequence[str] | None,
        project_id: str | None,
        kind: str,
        template: str,
        fields: dict[str, Any] | None,
        assumptions: Sequence[str] | None,
        start: str,
        client_key: str | None,
        also: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> Ticket:
        if client_key is not None:
            existing = conn.execute(
                "SELECT * FROM tickets WHERE client_key = ?", (client_key,),
            ).fetchone()
            if existing is not None:
                return self._row_to_ticket(existing)
        checks_list = list(checks or [])
        fields_dict = dict(fields or {})
        assumptions_list = list(assumptions or [])
        now = _now()
        ticket_id = self._new_id(conn)
        conn.execute(
            """
            INSERT INTO tickets(
                id, title, details, repo, project_id, priority, state,
                start, kind, template, fields_json, assumptions_json,
                checks_json, parent_id, depth, dedupe_key, client_key,
                created_at, updated_at, attempts, cancel_requested,
                question_json, answer_json, error, result_json,
                generation, crashes, waits, not_before, retry_requested,
                pipeline_hash, stage, phase, plan
            ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, NULL,
                      0, NULL, ?, ?, ?, 0, 0, NULL, NULL, NULL, NULL,
                      0, 0, 0, NULL, 0, NULL, NULL, 'work', ?)
            """,
            (
                ticket_id, title, details, repo, project_id, priority, start,
                "research" if kind == "plan" else kind, "research" if template == "plan" else template,
                _dumps(fields_dict), _dumps(assumptions_list),
                _dumps(checks_list), client_key, now, now, int(kind == "plan"),
            ),
        )
        self._append_event(
            conn, ticket_id, "created",
            {"priority": priority}, project_id=project_id,
        )
        if also is not None:
            also(conn, ticket_id)
        created = self._get_on(conn, ticket_id)
        assert created is not None
        return created

    def add(
        self,
        title: str,
        details: str = "",
        repo: str | None = None,
        priority: str = "normal",
        checks: Sequence[str] | None = None,
        project_id: str | None = None,
        kind: str = "work",
        template: str = "free",
        fields: dict[str, Any] | None = None,
        assumptions: Sequence[str] | None = None,
        start: str = "auto",
        client_key: str | None = None,
        also: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> Ticket:
        if priority not in PRIORITIES:
            raise ValueError(f"unknown priority: {priority}")
        if kind not in KINDS:
            raise ValueError(f"unknown kind: {kind}")
        if template not in TEMPLATES:
            raise ValueError(f"unknown template: {template}")
        if start not in STARTS:
            raise ValueError(f"unknown start: {start}")
        if repo is not None:
            repo = str(repo)
        if project_id is not None:
            project_id = str(project_id)
        with self._connect(immediate=True) as conn:
            return self._insert_ticket(
                conn,
                title=title,
                details=details,
                repo=repo,
                priority=priority,
                checks=checks,
                project_id=project_id,
                kind=kind,
                template=template,
                fields=fields,
                assumptions=assumptions,
                start=start,
                client_key=client_key,
                also=also,
            )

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
            known = self._same_followup(conn, parent_row["project_id"], title)
            if known is not None:
                # One ticket for both, with what each one says: nothing that was reported is lost.
                mark = f"Also reported by {parent} ({key}): {title}"
                if mark not in known["details"]:
                    conn.execute(
                        "UPDATE tickets SET details = ?, updated_at = ? WHERE id = ?",
                        (f"{known['details']}\n\n{mark}\n\n{details}".strip(), _now(), known["id"]),
                    )
                return known["id"]
            # Change tickets and subtickets share parent_id but are not follow-ups.
            count = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE parent_id = ? "
                "AND (dedupe_key IS NULL OR (dedupe_key NOT LIKE 'change:%' "
                "AND dedupe_key NOT LIKE 'split:%'))",
                (parent,),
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
                    id, title, details, repo, project_id, priority, state,
                    checks_json, parent_id, depth, dedupe_key, created_at,
                    updated_at, attempts, cancel_requested, question_json,
                    answer_json, error, result_json
                ) VALUES (?, ?, ?, ?, ?, 'low', 'queued', ?, ?, ?, ?, ?, ?, 0, 0,
                          NULL, NULL, NULL, NULL)
                """,
                (
                    ticket_id, title, details, parent_row["repo"],
                    parent_row["project_id"], parent_row["checks_json"],
                    parent, depth, key, now, now,
                ),
            )
            self._append_event(
                conn, ticket_id, "created",
                {"parent_id": parent, "key": key, "priority": "low"},
            )
            return ticket_id

    @staticmethod
    def _same_followup(conn: sqlite3.Connection, project_id: str | None, title: str) -> sqlite3.Row | None:
        """A follow-up of the project that nobody has started and that says the same in almost the same words."""
        words = _title_words(title)
        if project_id is None or not words:
            return None
        for row in conn.execute(
            "SELECT id, title, details FROM tickets WHERE project_id = ? AND state = 'queued' AND attempts = 0 "
            "AND parent_id IS NOT NULL AND dedupe_key NOT LIKE 'change:%' AND dedupe_key NOT LIKE 'split:%' "
            "ORDER BY created_at", (project_id,),
        ):
            other = _title_words(row["title"])
            if other and len(words & other) / len(words | other) >= SAME_TITLE:
                return row
        return None

    def add_subticket(
        self, parent: str | Ticket, key: str, title: str, details: str,
    ) -> str:
        if not key:
            raise ValueError("subticket key must not be empty")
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
            if depth > self.split_depth:
                raise ValueError(
                    f"subticket depth {depth} exceeds limit {self.split_depth}",
                )
            count = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE parent_id = ? "
                "AND dedupe_key LIKE 'split:%'",
                (parent,),
            ).fetchone()[0]
            limit = self.tickets_per_plan if parent_row["plan"] else self.subtickets_per_split
            if count >= limit:
                raise ValueError(f"subticket limit {limit} reached for {parent}")
            ticket_id = self._new_id(conn)
            now = _now()
            start = "now" if parent_row["start"] == "now" else "auto"
            priority = parent_row["priority"] if parent_row["plan"] else "high"
            conn.execute(
                """
                INSERT INTO tickets(
                    id, title, details, repo, project_id, priority, state,
                    start, kind, template, fields_json, assumptions_json,
                    checks_json, parent_id, depth, dedupe_key, client_key,
                    created_at, updated_at, attempts, cancel_requested,
                    question_json, answer_json, error, result_json,
                    generation, crashes, waits, not_before, retry_requested,
                    pipeline_hash, stage, phase
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, 'work', 'free',
                          '{}', '[]', ?, ?, ?, ?, NULL, ?, ?, 0, 0, NULL, NULL,
                          NULL, NULL, 0, 0, 0, NULL, 0, NULL, NULL, 'work')
                """,
                (
                    ticket_id, title, details, parent_row["repo"],
                    parent_row["project_id"], priority, start,
                    parent_row["checks_json"], parent, depth, key, now, now,
                ),
            )
            self._append_event(
                conn, ticket_id, "created",
                {"parent_id": parent, "key": key, "priority": priority},
            )
            return ticket_id

    def verify_children(self, ticket_id: str, ids: Sequence[str]) -> set[str]:
        wanted = list(dict.fromkeys(str(item) for item in ids))
        if not wanted:
            return set()
        placeholders = ", ".join("?" for _ in wanted)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM tickets WHERE id IN ({placeholders}) "
                "AND parent_id = ?",
                (*wanted, _ticket_id(ticket_id)),
            ).fetchall()
        return {str(row["id"]) for row in rows}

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

    def start(self, ticket_id: str | Ticket) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            if ticket.state != "queued":
                raise StateError(
                    f"ticket {ticket_id}: start requires state 'queued', got "
                    f"{ticket.state}",
                )
            self._transition(ticket_id, ("queued",), "queued", conn=conn, start="now")
            self._append_event(conn, ticket_id, "started", {"start": "now"})
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def hold(self, ticket_id: str | Ticket) -> Ticket:
        return self.interrupt(ticket_id)

    def interrupt(self, ticket_id: str | Ticket) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            if ticket.state not in ("queued", "running"):
                raise StateError(
                    f"ticket {ticket_id}: interrupt requires state 'queued' or "
                    f"'running', got {ticket.state}",
                )
            self._transition(
                ticket_id, (ticket.state,), ticket.state, conn=conn, start="hold",
            )
            self._append_event(conn, ticket_id, "interrupted", {"start": "hold"})
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def set_stage(self, ticket_id: str | Ticket, stage: str | None) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            if self._get_on(conn, ticket_id) is None:
                raise StateError(f"ticket not found: {ticket_id}")
            conn.execute(
                "UPDATE tickets SET stage = ?, updated_at = ? WHERE id = ?",
                (stage, _now(), ticket_id),
            )
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def set_pipeline_hash(
        self, ticket_id: str | Ticket, pipeline_hash: str | None,
    ) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            if self._get_on(conn, ticket_id) is None:
                raise StateError(f"ticket not found: {ticket_id}")
            conn.execute(
                "UPDATE tickets SET pipeline_hash = ?, updated_at = ? WHERE id = ?",
                (pipeline_hash, _now(), ticket_id),
            )
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def update(
        self,
        ticket_id: str | Ticket,
        *,
        title: str | None = None,
        details: str | None = None,
        fields: dict[str, Any] | None = None,
        assumptions: Sequence[str] | None = None,
    ) -> Ticket:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            if ticket.state != "queued" or ticket.attempts != 0:
                raise StateError(
                    f"ticket {ticket_id}: update requires queued with attempts 0, "
                    f"got state {ticket.state} and {ticket.attempts} attempts",
                )
            changes: dict[str, Any] = {}
            if title is not None:
                changes["title"] = title
            if details is not None:
                changes["details"] = details
            if fields is not None:
                changes["fields"] = dict(fields)
            if assumptions is not None:
                changes["assumptions"] = list(assumptions)
            if changes:
                self._transition(
                    ticket_id, ("queued",), "queued", conn=conn, **changes,
                )
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def answer(
        self,
        ticket_id: str | Ticket,
        text: str,
        *,
        interrupt_id: str | None = None,
        decision: str | None = None,
        skip: Iterable[str] | None = None,
        how: str | None = None,
        by_user: bool = True,
        repair: Mapping[str, Any] | None = None,
    ) -> Ticket:
        """`skip`, only with "fix": the changes of the card that the project's settings of now replace. `how`, only
        with "fix": "stronger" or "split". `repair`: what the service writes down when it answers by itself."""
        ticket_id = _ticket_id(ticket_id)
        if decision is not None and decision not in ("approve", "reject", "fix", "diagnose"):
            raise ValueError(f"unknown decision: {decision}")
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
            current = question.get("interrupt_id")
            if interrupt_id is not None and interrupt_id != current:
                raise ConflictError(
                    f"ticket {ticket_id}: another question is pending "
                    f"(waiting on interrupt {current!r})",
                )
            answer: dict[str, Any] = {"interrupt_id": current, "text": text}
            if decision is not None:
                answer["decision"] = decision
            if skip is not None:
                answer["skip"] = list(skip)
            if how is not None:
                answer["how"] = how
            self._transition(
                ticket_id, ("needs_you",), "queued", conn=conn,
                answer=answer, error=None, cancel_requested=False,
                crashes=0, waits=0, not_before=None,
            )
            event_data: dict[str, Any] = {"interrupt_id": current}
            if decision is not None:
                event_data["decision"] = decision
            if not by_user:
                event_data["auto"] = True
            self._append_event(conn, ticket_id, "answered", event_data)
            if repair is not None:
                self._append_event(conn, ticket_id, "auto_fix", repair)
            updated = self._get_on(conn, ticket_id)
        assert updated is not None
        return updated

    def repairs(self, ticket_id: str | Ticket) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        """What the service did by itself: all of it, what came after the user last had a say, and the input tokens
        spent since then."""
        ticket_id = _ticket_id(ticket_id)
        every: list[dict[str, Any]] = []
        recent: list[dict[str, Any]] = []
        since = ""
        with self._connect() as conn:
            for row in conn.execute(
                "SELECT at, kind, data FROM events WHERE ticket_id = ? "
                "AND kind IN ('auto_fix', 'answered', 'retried', 'new_generation') ORDER BY seq", (ticket_id,),
            ):
                data = json.loads(row["data"] or "{}")
                if row["kind"] == "auto_fix":
                    every.append({**data, "at": row["at"]})
                    recent.append(every[-1])
                elif not data.get("auto"):
                    recent, since = [], row["at"]
            spent = conn.execute(
                "SELECT COALESCE(SUM(u.input_tokens), 0) FROM run_usage u JOIN runs r ON r.id = u.run_id "
                "WHERE r.ticket_id = ? AND r.started_at >= ?", (ticket_id, since),
            ).fetchone()[0]
        return every, recent, int(spent)

    def retry(self, ticket_id: str | Ticket) -> Ticket:
        return self._mutate(
            _ticket_id(ticket_id), ("failed", "cancelled"), "queued", "retried",
            error=None, cancel_requested=False, result=None,
            crashes=0, waits=0, not_before=None, retry_requested=True,
            start="now",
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
                    cancel_requested=False, start="auto",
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
        """Ticket ids failed by the crash limit whose worktree still needs securing."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ticket_id, kind FROM events "
                "WHERE kind IN ('needs_secure', 'crash_secured') ORDER BY seq ASC",
            ).fetchall()
        pending: dict[str, bool] = {}
        order: list[str] = []
        for row in rows:
            ticket_id = row["ticket_id"]
            if ticket_id is None:
                continue
            if row["kind"] == "needs_secure":
                if ticket_id not in pending:
                    order.append(ticket_id)
                pending[ticket_id] = True
            else:
                pending[ticket_id] = False
        return [ticket_id for ticket_id in order if pending[ticket_id]]

    def clear_crashed(self, ticket_id: str | Ticket) -> None:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            self._append_event(conn, ticket_id, "crash_secured")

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
            self._append_event(conn, ticket_id, "warning", {"warning": warning})
            updated = self._get_on(conn, ticket_id)
        return updated

    def get(self, ticket_id: str | Ticket) -> Ticket | None:
        with self._connect() as conn:
            return self._get_on(conn, _ticket_id(ticket_id))

    def list(
        self,
        state: str | None = None,
        *,
        project_id: str | None = None,
        states: Iterable[str] | None = None,
        limit: int | None = None,
        before: str | None = None,
    ) -> list[Ticket]:
        if state is not None and states is not None:
            raise ValueError("give state or states, not both")
        if state is not None:
            states = (state,)
        if states is not None:
            if isinstance(states, str):
                states = (states,)
            states = tuple(states)
            for item in states:
                if item not in STATES:
                    raise ValueError(f"unknown state: {item}")
            if not states:
                return []
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        where: list[str] = []
        params: list[Any] = []
        with self._connect() as conn:
            if before is not None:
                anchor = conn.execute(
                    f"SELECT {_RANK_SQL} AS rank, created_at, rowid AS rid "
                    "FROM tickets WHERE id = ?",
                    (before,),
                ).fetchone()
                if anchor is None:
                    return []
                where.append(
                    f"({_RANK_SQL} < ? OR ({_RANK_SQL} = ? AND "
                    "(created_at < ? OR (created_at = ? AND rowid < ?))))"
                )
                params.extend([
                    anchor["rank"], anchor["rank"], anchor["created_at"],
                    anchor["created_at"], anchor["rid"],
                ])
            if project_id is not None:
                where.append("project_id = ?")
                params.append(project_id)
            if states is not None:
                placeholders = ", ".join("?" for _ in states)
                where.append(f"state IN ({placeholders})")
                params.extend(states)
            clause = f"WHERE {' AND '.join(where)}" if where else ""
            order = _ORDER_BY_DESC if before is not None else _ORDER_BY
            sql = f"SELECT * FROM tickets {clause} {order}"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            if before is not None:
                rows.reverse()
            return [self._row_to_ticket(row) for row in rows]

    def counts(self, project_id: str | None = None) -> Any:
        """Counts of queued, running, needs_you and failed tickets.

        With a project_id returns that project's counts; without one returns a
        mapping project_id -> counts.
        """
        wanted = ("queued", "running", "needs_you", "failed")
        empty = {state: 0 for state in wanted}
        with self._connect() as conn:
            if project_id is not None:
                result = dict(empty)
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS n FROM tickets "
                    "WHERE project_id = ? GROUP BY state",
                    (project_id,),
                ).fetchall()
                for row in rows:
                    if row["state"] in result:
                        result[row["state"]] = row["n"]
                return result
            per_project: dict[str, dict[str, int]] = {}
            rows = conn.execute(
                "SELECT project_id, state, COUNT(*) AS n FROM tickets "
                "WHERE project_id IS NOT NULL GROUP BY project_id, state",
            ).fetchall()
            for row in rows:
                counts = per_project.setdefault(row["project_id"], dict(empty))
                if row["state"] in counts:
                    counts[row["state"]] = row["n"]
            return per_project

    def next_for(self, project_id: str, mode: str, now: str) -> str | None:
        if mode not in ("auto", "manual"):
            raise ValueError(f"unknown project mode: {mode}")
        with self._connect() as conn:
            for row in conn.execute(
                """
                SELECT * FROM tickets
                WHERE project_id = ?
                  AND (state = 'running'
                       OR (state = 'queued'
                           AND (not_before IS NULL OR not_before <= ?)
                           AND (start = 'now'
                                OR (start = 'auto' AND ? = 'auto'))))
                ORDER BY state = 'running' DESC,
                         CASE priority
                             WHEN 'high' THEN 0
                             WHEN 'normal' THEN 1
                             ELSE 2
                         END,
                         created_at, rowid
                """,
                (project_id, now, mode),
            ).fetchall():
                if row["state"] == "running" or self._goes_first(conn, row) is None:
                    return row["id"]
            return None

    @staticmethod
    def _goes_first(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
        """The parts of a split or a plan run in order, each from the result of the one before. The first earlier
        part, or part of that part, that has not ended."""
        if not str(row["dedupe_key"] or "").startswith("split:"):
            return None
        return conn.execute(
            """
            WITH RECURSIVE earlier(id, state) AS (
                SELECT id, state FROM tickets
                WHERE parent_id = ? AND dedupe_key LIKE 'split:%'
                  AND rowid < (SELECT rowid FROM tickets WHERE id = ?)
                UNION
                SELECT t.id, t.state FROM tickets t JOIN earlier e ON t.parent_id = e.id
                WHERE e.state = 'split' AND t.dedupe_key LIKE 'split:%'
            )
            SELECT t.id, t.title FROM earlier e JOIN tickets t ON t.id = e.id
            WHERE e.state NOT IN ('done', 'cancelled', 'split') ORDER BY t.rowid LIMIT 1
            """,
            (row["parent_id"], row["id"]),
        ).fetchone()

    def waits_for(self, ticket_id: str | Ticket) -> dict[str, str] | None:
        """The ticket that has to end before this queued one starts."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (_ticket_id(ticket_id),)).fetchone()
            first = self._goes_first(conn, row) if row is not None and row["state"] == "queued" else None
            return None if first is None else {"id": first["id"], "title": first["title"]}

    def changes(self, ticket_id: str | Ticket) -> list[Change]:
        ticket_id = _ticket_id(ticket_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM changes WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,),
            ).fetchall()
            return [self._row_to_change(row) for row in rows]

    def pending_changes(self, ticket_id: str | Ticket) -> list[Change]:
        ticket_id = _ticket_id(ticket_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM changes WHERE ticket_id = ? AND state = 'pending' "
                "ORDER BY id ASC",
                (ticket_id,),
            ).fetchall()
            return [self._row_to_change(row) for row in rows]

    def add_change(
        self, ticket_id: str | Ticket, text: str, *, now: bool = False,
        also: Callable[[sqlite3.Connection, int], None] | None = None,
    ) -> Change:
        ticket_id = _ticket_id(ticket_id)
        with self._connect(immediate=True) as conn:
            ticket = self._get_on(conn, ticket_id)
            if ticket is None:
                raise StateError(f"ticket not found: {ticket_id}")
            created_at = _now()
            cursor = conn.execute(
                "INSERT INTO changes(ticket_id, text, state, created_at) "
                "VALUES (?, ?, 'pending', ?)",
                (ticket_id, text, created_at),
            )
            change_id = int(cursor.lastrowid)
            if now and ticket.state in ("queued", "running", "needs_you"):
                self._transition(
                    ticket_id, (ticket.state,), ticket.state, conn=conn, start="now",
                )
            self._append_event(
                conn, ticket_id, "change",
                {"id": change_id, "state": "pending"},
            )
            if also is not None:
                also(conn, change_id)
            row = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,),
            ).fetchone()
        return self._row_to_change(row)

    def mark_applied(
        self, ids: Iterable[int], effect: str,
    ) -> list[Change]:
        if effect not in CHANGE_EFFECTS:
            raise ValueError(f"unknown change effect: {effect}")
        wanted = list(ids)
        if not wanted:
            return []
        placeholders = ", ".join("?" for _ in wanted)
        with self._connect(immediate=True) as conn:
            rows = conn.execute(
                f"SELECT * FROM changes WHERE id IN ({placeholders}) "
                "AND state = 'pending' ORDER BY id ASC",
                wanted,
            ).fetchall()
            if not rows:
                return []
            applied_at = _now()
            updated: list[Change] = []
            for row in rows:
                conn.execute(
                    "UPDATE changes SET state = 'applied', effect = ?, "
                    "applied_at = ? WHERE id = ? AND state = 'pending'",
                    (effect, applied_at, row["id"]),
                )
                self._append_event(
                    conn, row["ticket_id"], "change",
                    {"id": row["id"], "state": "applied", "effect": effect},
                )
                fetched = conn.execute(
                    "SELECT * FROM changes WHERE id = ?", (row["id"],),
                ).fetchone()
                updated.append(self._row_to_change(fetched))
            return updated

    def add_change_ticket(
        self, ticket_id: str | Ticket, change_id: int, text: str,
    ) -> str:
        ticket_id = _ticket_id(ticket_id)
        key = f"change:{change_id}"
        with self._connect(immediate=True) as conn:
            parent_row = conn.execute(
                "SELECT * FROM tickets WHERE id = ?", (ticket_id,),
            ).fetchone()
            if parent_row is None:
                raise ValueError(f"unknown parent ticket: {ticket_id}")
            change_row = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,),
            ).fetchone()
            if change_row is None:
                raise ValueError(f"unknown change: {change_id}")
            if change_row["ticket_id"] != ticket_id:
                raise ValueError(
                    f"change {change_id} does not belong to ticket {ticket_id}",
                )
            existing = conn.execute(
                "SELECT id FROM tickets WHERE parent_id = ? AND dedupe_key = ?",
                (ticket_id, key),
            ).fetchone()
            if existing is not None:
                new_id = existing["id"]
                if (
                    change_row["state"] != "moved"
                    or change_row["new_ticket_id"] != new_id
                ):
                    applied_at = change_row["applied_at"] or _now()
                    conn.execute(
                        "UPDATE changes SET state = 'moved', effect = 'new_ticket', "
                        "new_ticket_id = ?, applied_at = ? WHERE id = ?",
                        (new_id, applied_at, change_id),
                    )
                    self._append_event(
                        conn, ticket_id, "change",
                        {
                            "id": change_id, "state": "moved",
                            "effect": "new_ticket", "new_ticket_id": new_id,
                        },
                    )
                return new_id
            new_id = self._new_id(conn)
            now = _now()
            start = "now" if parent_row["start"] == "now" else "auto"
            title = " ".join(text.split())[:100] or "Change"
            # A wish about a merge or an answer is still new work.
            kind = "work" if parent_row["kind"] == "merge" or parent_row["plan"] else parent_row["kind"]
            conn.execute(
                """
                INSERT INTO tickets(
                    id, title, details, repo, project_id, priority, state,
                    start, kind, template, fields_json, assumptions_json,
                    checks_json, parent_id, depth, dedupe_key, client_key,
                    created_at, updated_at, attempts, cancel_requested,
                    question_json, answer_json, error, result_json,
                    generation, crashes, waits, not_before, retry_requested,
                    pipeline_hash, stage
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, '{}', '[]', ?, ?,
                          ?, ?, NULL, ?, ?, 0, 0, NULL, NULL, NULL, NULL,
                          0, 0, 0, NULL, 0, NULL, NULL)
                """,
                (
                    new_id, title, text, parent_row["repo"],
                    parent_row["project_id"], parent_row["priority"], start,
                    kind, "free" if kind == "work" else parent_row["template"],
                    parent_row["checks_json"], ticket_id,
                    parent_row["depth"] + 1, key, now, now,
                ),
            )
            self._append_event(
                conn, new_id, "created",
                {"parent_id": ticket_id, "key": key, "change_id": change_id,
                 "priority": parent_row["priority"]},
            )
            applied_at = change_row["applied_at"] or now
            conn.execute(
                "UPDATE changes SET state = 'moved', effect = 'new_ticket', "
                "new_ticket_id = ?, applied_at = ? WHERE id = ?",
                (new_id, applied_at, change_id),
            )
            self._append_event(
                conn, ticket_id, "change",
                {
                    "id": change_id, "state": "moved",
                    "effect": "new_ticket", "new_ticket_id": new_id,
                },
            )
            return new_id

    def put_document(self, digest: str, body: Any) -> None:
        """Keep a pipeline bundle under its hash. Never updated."""
        with self._connect(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO documents(hash, body, created_at) VALUES (?, ?, ?)",
                (digest, _dumps(body), _now()),
            )

    def get_document(self, digest: str) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT body FROM documents WHERE hash = ?", (digest,)).fetchone()
        return None if row is None else json.loads(row["body"])

    def project_state(self, project_id: str) -> ProjectState:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM project_state WHERE project_id = ?", (project_id,),
            ).fetchone()
            if row is None:
                return ProjectState(project_id=project_id, paused=False)
            return ProjectState(
                project_id=project_id,
                paused=bool(row["paused"]),
                pause_reason=row["pause_reason"],
            )

    def pause(self, project_id: str, reason: str | None = None) -> ProjectState:
        with self._connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO project_state(project_id, paused, pause_reason) "
                "VALUES (?, 1, ?) ON CONFLICT(project_id) DO UPDATE SET "
                "paused = 1, pause_reason = excluded.pause_reason",
                (project_id, reason),
            )
            self._append_event(
                conn, None, "project",
                {"id": project_id, "action": "pause"}, project_id=project_id,
            )
        return ProjectState(project_id=project_id, paused=True, pause_reason=reason)

    def resume(self, project_id: str) -> ProjectState:
        with self._connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO project_state(project_id, paused, pause_reason) "
                "VALUES (?, 0, NULL) ON CONFLICT(project_id) DO UPDATE SET "
                "paused = 0, pause_reason = NULL",
                (project_id,),
            )
            self._append_event(
                conn, None, "project",
                {"id": project_id, "action": "resume"}, project_id=project_id,
            )
        return ProjectState(project_id=project_id, paused=False)

    def adopt(self, repo: str | Path, project_id: str) -> list[str]:
        repo = str(repo)
        with self._connect(immediate=True) as conn:
            rows = conn.execute(
                "SELECT id FROM tickets WHERE repo = ? AND project_id IS NULL "
                "ORDER BY rowid ASC",
                (repo,),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if ids:
                conn.execute(
                    "UPDATE tickets SET project_id = ?, updated_at = ? "
                    "WHERE repo = ? AND project_id IS NULL",
                    (project_id, _now(), repo),
                )
        return ids

    def merges(self, project_id: str | None = None) -> list[Merge]:
        with self._connect() as conn:
            if project_id is None:
                rows = conn.execute(
                    "SELECT * FROM merges ORDER BY updated_at DESC, rowid DESC",
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM merges WHERE project_id = ? "
                    "ORDER BY updated_at DESC, rowid DESC",
                    (project_id,),
                ).fetchall()
            return [self._row_to_merge(row) for row in rows]

    def get_merge(self, ticket_id: str | Ticket) -> Merge | None:
        ticket_id = _ticket_id(ticket_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM merges WHERE ticket_id = ?", (ticket_id,),
            ).fetchone()
            return None if row is None else self._row_to_merge(row)

    def add_merge(
        self,
        ticket_id: str | Ticket,
        project_id: str,
        target_branch: str,
        target_sha: str,
        integration_sha: str,
        *,
        merge_sha: str | None = None,
        state: str = "preparing",
    ) -> Merge:
        ticket_id = _ticket_id(ticket_id)
        if state not in MERGE_STATES:
            raise ValueError(f"unknown merge state: {state}")
        updated_at = _now()
        with self._connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO merges(ticket_id, project_id, target_branch, "
                "target_sha, integration_sha, merge_sha, state, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ticket_id, project_id, target_branch, target_sha,
                    integration_sha, merge_sha, state, updated_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM merges WHERE ticket_id = ?", (ticket_id,),
            ).fetchone()
        return self._row_to_merge(row)

    _MERGE_FIELDS = {
        "project_id", "target_branch", "target_sha", "integration_sha",
        "merge_sha", "state",
    }

    def update_merge(self, ticket_id: str | Ticket, **fields: Any) -> Merge:
        ticket_id = _ticket_id(ticket_id)
        for key in fields:
            if key not in self._MERGE_FIELDS:
                raise ValueError(f"unknown merge field: {key}")
        if "state" in fields and fields["state"] not in MERGE_STATES:
            raise ValueError(f"unknown merge state: {fields['state']}")
        assignments = ["updated_at = ?"]
        values: list[Any] = [_now()]
        for key, value in fields.items():
            assignments.append(f"{key} = ?")
            values.append(value)
        values.append(ticket_id)
        with self._connect(immediate=True) as conn:
            if conn.execute(
                "SELECT 1 FROM merges WHERE ticket_id = ?", (ticket_id,),
            ).fetchone() is None:
                raise StateError(f"merge not found: {ticket_id}")
            conn.execute(
                f"UPDATE merges SET {', '.join(assignments)} WHERE ticket_id = ?",
                values,
            )
            row = conn.execute(
                "SELECT * FROM merges WHERE ticket_id = ?", (ticket_id,),
            ).fetchone()
        return self._row_to_merge(row)

    def ticket_by_client_key(self, client_key: str) -> Ticket | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE client_key = ?", (client_key,),
            ).fetchone()
        return None if row is None else self._row_to_ticket(row)

    def _get_branch_merge_on(
        self, conn: sqlite3.Connection, ticket_id: str,
    ) -> BranchMerge | None:
        row = conn.execute(
            "SELECT * FROM branch_merges WHERE ticket_id = ?", (ticket_id,),
        ).fetchone()
        return None if row is None else self._row_to_branch_merge(row)

    def get_branch_merge(self, ticket_id: str | Ticket) -> BranchMerge | None:
        ticket_id = _ticket_id(ticket_id)
        with self._connect() as conn:
            return self._get_branch_merge_on(conn, ticket_id)

    def branch_merges(self, project_id: str) -> list[BranchMerge]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM branch_merges WHERE project_id = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (project_id,),
            ).fetchall()
            return [self._row_to_branch_merge(row) for row in rows]

    def _insert_branch_merge_row(
        self,
        conn: sqlite3.Connection,
        ticket_id: str,
        *,
        project_id: str,
        target_branch: str,
        target_sha: str,
        start_sha: str,
        sources: Sequence[Source],
        updated_at: str,
    ) -> BranchMerge:
        payload = [{"name": source.name, "sha": source.sha, "inside": source.inside} for source in sources]
        conn.execute(
            "INSERT INTO branch_merges(ticket_id, project_id, target_branch, "
            "target_sha, start_sha, sources_json, merge_sha, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, 'preparing', ?)",
            (
                ticket_id, project_id, target_branch, target_sha, start_sha,
                _dumps(payload), updated_at,
            ),
        )
        result = self._get_branch_merge_on(conn, ticket_id)
        assert result is not None
        return result

    def add_branch_merge(
        self,
        *,
        title: str,
        details: str,
        repo: str,
        project_id: str,
        target_branch: str,
        target_sha: str,
        start_sha: str,
        sources: Sequence[Source],
        client_key: str,
        replaces: str | None = None,
        checks: Iterable[str] | None = None,
    ) -> BranchMerge:
        project_id = str(project_id)
        repo = str(repo)
        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM tickets WHERE client_key = ?", (client_key,),
            ).fetchone()
            if existing is not None:
                branch = self._get_branch_merge_on(conn, existing["id"])
                if branch is not None and branch.project_id == project_id:
                    return branch
                raise ConflictError(f"client key already used: {client_key}")
            now = _now()
            if replaces is not None:
                replaced_id = _ticket_id(replaces)
                cursor = conn.execute(
                    "UPDATE branch_merges SET state = 'discarded', updated_at = ? "
                    "WHERE ticket_id = ?",
                    (now, replaced_id),
                )
                if cursor.rowcount != 1:
                    raise StateError(f"merge not found: {replaced_id}")
            ticket = self._insert_ticket(
                conn,
                title=title,
                details=details,
                repo=repo,
                priority="high",
                checks=None if checks is None else list(checks),
                project_id=project_id,
                kind="merge",
                template="free",
                fields=None,
                assumptions=None,
                start="now",
                client_key=client_key,
            )
            return self._insert_branch_merge_row(
                conn,
                ticket.id,
                project_id=project_id,
                target_branch=target_branch,
                target_sha=target_sha,
                start_sha=start_sha,
                sources=sources,
                updated_at=now,
            )

    _BRANCH_MERGE_FIELDS = {"target_sha", "merge_sha", "state"}

    def update_branch_merge(
        self, ticket_id: str | Ticket, **fields: Any,
    ) -> BranchMerge:
        ticket_id = _ticket_id(ticket_id)
        for key in fields:
            if key not in self._BRANCH_MERGE_FIELDS:
                raise ValueError(f"unknown branch merge field: {key}")
        if "state" in fields and fields["state"] not in MERGE_STATES:
            raise ValueError(f"unknown merge state: {fields['state']}")
        assignments = ["updated_at = ?"]
        values: list[Any] = [_now()]
        for key, value in fields.items():
            assignments.append(f"{key} = ?")
            values.append(value)
        values.append(ticket_id)
        with self._connect(immediate=True) as conn:
            if conn.execute(
                "SELECT 1 FROM branch_merges WHERE ticket_id = ?", (ticket_id,),
            ).fetchone() is None:
                raise StateError(f"merge not found: {ticket_id}")
            conn.execute(
                f"UPDATE branch_merges SET {', '.join(assignments)} "
                "WHERE ticket_id = ?",
                values,
            )
            result = self._get_branch_merge_on(conn, ticket_id)
        assert result is not None
        return result

    def _select_events(
        self,
        *,
        after: int,
        limit: int | None,
        ticket_id: str | None,
        project_id: str | None,
        run_id: int | None,
        kinds: Iterable[str] | None,
        before: int | None,
        latest: bool,
    ) -> list[Event]:
        if limit is not None and limit <= 0:
            return []
        where: list[str] = ["seq > ?"]
        params: list[Any] = [after]
        if before is not None:
            where.append("seq < ?")
            params.append(before)
        if ticket_id is not None:
            where.append("ticket_id = ?")
            params.append(ticket_id)
        if project_id is not None:
            where.append("project_id = ?")
            params.append(project_id)
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if kinds is not None:
            if isinstance(kinds, str):
                kinds = (kinds,)
            kinds = tuple(kinds)
            if not kinds:
                return []
            placeholders = ", ".join("?" for _ in kinds)
            where.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        order = "DESC" if latest else "ASC"
        sql = (
            "SELECT * FROM events "
            f"WHERE {' AND '.join(where)} ORDER BY seq {order}"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        events = [self._row_to_event(row) for row in rows]
        if latest:
            events.reverse()
        return events

    def read_events(
        self,
        after: int = 0,
        limit: int = 200,
        ticket_id: str | Ticket | None = None,
        project_id: str | None = None,
        run_id: int | None = None,
        kinds: Iterable[str] | None = None,
        before: int | None = None,
        latest: bool = False,
    ) -> list[Event]:
        tid = _ticket_id(ticket_id) if ticket_id is not None else None
        return self._select_events(
            after=after,
            limit=limit,
            ticket_id=tid,
            project_id=project_id,
            run_id=run_id,
            kinds=kinds,
            before=before,
            latest=latest,
        )

    def last_seq(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events",
            ).fetchone()
            max_seq = int(row["max_seq"])
            seq_row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'events'",
            ).fetchone()
            return max(max_seq, int(seq_row["seq"]) if seq_row is not None else 0)

    def events(self, ticket_id: str | Ticket) -> list[Event]:
        ticket_id = _ticket_id(ticket_id)
        return self._select_events(
            after=0,
            limit=None,
            ticket_id=ticket_id,
            project_id=None,
            run_id=None,
            kinds=None,
            before=None,
            latest=False,
        )

    def event(
        self,
        kind: str,
        data: Any | None = None,
        *,
        ticket_id: str | Ticket | None = None,
        project_id: str | None = None,
        run_id: int | None = None,
    ) -> int:
        tid = _ticket_id(ticket_id) if ticket_id is not None else None
        with self._connect(immediate=True) as conn:
            return self._append_event(
                conn, tid, kind, data, project_id=project_id, run_id=run_id,
            )

    def add_event(self, ticket_id: str | Ticket, kind: str, data: Any | None = None) -> None:
        self.event(kind, data, ticket_id=ticket_id)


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
        event_data: dict[str, Any] | None = None, *,
        cancel_fields: dict[str, Any] | None = None, **fields: Any,
    ) -> None:
        self._ensure_active()
        with self._queue._connect(immediate=True) as conn:
            if to_state == "queued":
                row = conn.execute(
                    "SELECT cancel_requested FROM tickets WHERE id = ?",
                    (self._ticket.id,),
                ).fetchone()
                if row is not None and int(row["cancel_requested"]):
                    to_state = "cancelled"
                    event_kind = "cancelled"
                    event_data = {}
                    fields = {
                        **fields,
                        "error": None,
                        "result": None,
                        "crashes": 0,
                        "waits": 0,
                        "retry_requested": False,
                        "start": "auto",
                        "not_before": None,
                        "cancel_requested": False,
                        **(cancel_fields or {}),
                    }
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
            crashes=0, waits=0, retry_requested=False, start="auto",
        )

    def request_split(self, reason: str) -> None:
        generation = self._ticket.generation
        next_generation = generation + 1
        self._finish(
            "queued", "split_requested",
            {"reason": reason, "generation": next_generation},
            phase="subdivide", generation=next_generation, pipeline_hash=None,
            result={"status": "split_requested", "reason": reason},
            cancel_fields={
                "phase": self._ticket.phase,
                "generation": generation,
                "pipeline_hash": self._ticket.pipeline_hash,
            },
        )

    def split(self, result: Any) -> None:
        data = result if isinstance(result, dict) else {}
        self._finish(
            "split", "split",
            {"children": data.get("children"), "reason": data.get("reason")},
            result=result, error=None, crashes=0, waits=0,
            retry_requested=False, start="auto",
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
            crashes=0, waits=0, retry_requested=False, start="auto",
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
            crashes=0, waits=0, retry_requested=False, start="auto",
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
                        retry_requested=False, start="auto",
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
