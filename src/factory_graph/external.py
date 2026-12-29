"""Requests filed by chats outside the app. Nothing here makes a ticket, a change or a checks change."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .queue import StateError, TicketQueue

MAX_PENDING = 20
MAX_PER_HOUR = 30
MAX_CHARS = 20_000
REPEAT = timedelta(hours=24)
KEEP_DISCARDED = timedelta(days=30)

_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
_HIDDEN_EXTRA = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}
_HIDDEN_RANGES = ((0x180B, 0x180F), (0xFE00, 0xFE0E), (0xE0000, 0xE0FFF))
_BLANK = re.compile(r"(?:\n[ \t]*){6,}|[ \t]{80,}")


class TooMany(Exception):
    """A limit of section 5 would be exceeded."""

    def __init__(self, what: str) -> None:
        self.what = what
        super().__init__(f"too many requests: {what}")


def _refused_char(char: str) -> bool:
    if unicodedata.category(char) in _CATEGORIES:
        return True
    code = ord(char)
    if code in _HIDDEN_EXTRA:
        return True
    return any(low <= code <= high for low, high in _HIDDEN_RANGES)


def hidden(text: str) -> int | None:
    """Offset of the first character that must not reach the app, or None."""
    normalized = text.replace("\r\n", "\n")
    for offset, char in enumerate(normalized):
        if char in "\n\t":
            continue
        if _refused_char(char):
            return offset
    return None


def blank(text: str) -> bool:
    """Text that pushes the rest out of view in a card."""
    return bool(_BLANK.search(text.replace("\r\n", "\n")))


def plain(text: str, limit: int) -> str:
    """One line, hidden characters dropped, with an ellipsis at the cap."""
    if limit <= 0:
        return ""
    normalized = text.replace("\r\n", "\n")
    kept = "".join(
        " " if char in "\n\t" else "" if _refused_char(char) else char
        for char in normalized
    )
    line = " ".join(kept.split())
    if len(line) <= limit:
        return line
    if limit == 1:
        return "…"
    return line[: limit - 1].rstrip() + "…"


class ExternalStore:
    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "project_id": row["project_id"],
            "ticket_id": row["ticket_id"],
            "change_id": row["change_id"],
            "title": row["title"],
            "body": json.loads(row["body_json"]),
            "body_json": row["body_json"],
            "client": row["client"],
            "digest": row["digest"],
            "state": row["state"],
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
        }

    def _new_id(self, conn: sqlite3.Connection) -> str:
        for _ in range(100):
            candidate = "r-" + secrets.token_hex(4)
            found = conn.execute(
                "SELECT 1 FROM requests WHERE id = ?", (candidate,),
            ).fetchone()
            if found is None:
                return candidate
        raise RuntimeError("could not allocate a unique request id")

    def create(
        self,
        *,
        kind: str,
        project_id: str,
        title: str,
        body: dict[str, Any],
        client: str,
        ticket_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if kind not in ("ticket", "change", "checks"):
            raise ValueError(f"unknown request kind: {kind}")
        moment = datetime.now(timezone.utc)
        now = moment.isoformat(timespec="microseconds")
        keep_before = (moment - KEEP_DISCARDED).isoformat(timespec="microseconds")
        repeat_since = (moment - REPEAT).isoformat(timespec="microseconds")
        hour_since = (moment - timedelta(hours=1)).isoformat(timespec="microseconds")
        payload = [
            kind, project_id, ticket_id, title if kind == "ticket" else "", body,
        ]
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        stored_client = plain(client, 80) or "unknown"
        with self.queue.transaction() as conn:
            conn.execute(
                "DELETE FROM requests WHERE state = 'discarded' "
                "AND (created_at < ? OR COALESCE(decided_at, created_at) < ?)",
                (keep_before, keep_before),
            )
            existing = conn.execute(
                "SELECT * FROM requests WHERE digest = ? "
                "AND (state = 'pending' OR created_at >= ?) "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (digest, repeat_since),
            ).fetchone()
            if existing is not None:
                return self._row(existing), True
            pending = int(conn.execute(
                "SELECT COUNT(*) FROM requests WHERE project_id = ? AND state = 'pending'",
                (project_id,),
            ).fetchone()[0])
            if pending >= MAX_PENDING:
                raise TooMany("pending")
            recent = int(conn.execute(
                "SELECT COUNT(*) FROM requests WHERE created_at >= ?",
                (hour_since,),
            ).fetchone()[0])
            if recent >= MAX_PER_HOUR:
                raise TooMany("rate")
            request_id = self._new_id(conn)
            conn.execute(
                """
                INSERT INTO requests(
                    id, kind, project_id, ticket_id, change_id, title,
                    body_json, client, digest, state, created_at, decided_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (
                    request_id, kind, project_id, ticket_id, title,
                    json.dumps(body, ensure_ascii=False), stored_client, digest, now,
                ),
            )
            self.queue.append_event(
                conn, None, "project", {"id": project_id, "action": "request"},
                project_id=project_id,
            )
            made = conn.execute(
                "SELECT * FROM requests WHERE id = ?", (request_id,),
            ).fetchone()
        return self._row(made), False

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self.queue.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT * FROM requests WHERE id = ?", (request_id,),
            ).fetchone()
        return None if row is None else self._row(row)

    def list(
        self,
        project_id: str,
        *,
        ticket_id: str | None = None,
        states: Iterable[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        where = ["project_id = ?"]
        params: list[Any] = [project_id]
        if ticket_id is not None:
            where.append("ticket_id = ?")
            params.append(ticket_id)
        if states is not None:
            wanted = [states] if isinstance(states, str) else list(states)
            if not wanted:
                return []
            where.append(f"state IN ({', '.join('?' for _ in wanted)})")
            params.extend(wanted)
        params.append(min(limit, 100))
        sql = (
            f"SELECT * FROM requests WHERE {' AND '.join(where)} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )
        with self.queue.transaction(immediate=False) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row(row) for row in rows]

    def settle(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        state: str,
        *,
        ticket_id: str | None = None,
        change_id: int | None = None,
    ) -> None:
        if state not in ("confirmed", "discarded"):
            raise ValueError(f"unknown request state: {state}")
        row = conn.execute(
            "SELECT project_id FROM requests WHERE id = ?", (request_id,),
        ).fetchone()
        if row is None:
            raise StateError(f"request not found: {request_id}")
        cursor = conn.execute(
            "UPDATE requests SET state = ?, ticket_id = COALESCE(?, ticket_id), "
            "change_id = ?, decided_at = ? WHERE id = ? AND state = 'pending'",
            (state, ticket_id, change_id, datetime.now(timezone.utc).isoformat(
                timespec="microseconds",
            ), request_id),
        )
        if cursor.rowcount != 1:
            raise StateError(f"request {request_id} is not pending")
        self.queue.append_event(
            conn, None, "project",
            {"id": row["project_id"], "action": "request_decided"},
            project_id=row["project_id"],
        )

    def discard_project(self, project_id: str) -> None:
        with self.queue.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM requests WHERE project_id = ? AND state = 'pending' "
                "ORDER BY created_at ASC, rowid ASC",
                (project_id,),
            ).fetchall()
            for row in rows:
                self.settle(conn, row["id"], "discarded")
