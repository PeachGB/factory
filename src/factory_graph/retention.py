"""Event and checkpoint retention (ARCHITECTURE 2.3).

Deletes old run-log events in small committed batches so retention never holds
the write lock for long. Runs, run_usage and all other events are kept.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from . import db

RETENTION_KINDS = ("tool", "text", "usage", "try")
BATCH_SIZE = 500
BATCH_PAUSE_S = 0.01


@dataclass(frozen=True)
class RetentionResult:
    events_deleted: int = 0
    session_files_deleted: int = 0
    handover_files_deleted: int = 0
    checkpoint_threads_deleted: int = 0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cutoff(now: datetime | None, event_days: int) -> str:
    moment = _now() if now is None else now
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc) - timedelta(days=event_days)
    return moment.isoformat(timespec="microseconds")


def _delete_ticket_events(
    db_path: Path, ticket_id: str, *, batch_size: int, pause_s: float,
) -> int:
    deleted = 0
    placeholders = ", ".join("?" for _ in RETENTION_KINDS)
    while True:
        conn = db.connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT seq FROM events WHERE ticket_id = ? "
                f"AND kind IN ({placeholders}) ORDER BY seq LIMIT ?",
                (ticket_id, *RETENTION_KINDS, batch_size),
            ).fetchall()
            seqs = [int(row["seq"]) for row in rows]
            if seqs:
                marks = ", ".join("?" for _ in seqs)
                conn.execute(f"DELETE FROM events WHERE seq IN ({marks})", seqs)
            conn.execute("COMMIT")
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()
        deleted += len(seqs)
        if len(seqs) < batch_size:
            return deleted
        if pause_s > 0:
            time.sleep(pause_s)


def _delete_prefixed_files(directory: Path, ticket_id: str) -> int:
    if not directory.is_dir():
        return 0
    deleted = 0
    prefix = f"{ticket_id}-"
    exact = f"{ticket_id}.json"
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        if entry.name != exact and not entry.name.startswith(prefix):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            os.unlink(entry.path)
            deleted += 1
        except OSError:
            continue
    return deleted


def _delete_checkpoint_thread(state_dir: Path, thread_id: str) -> int:
    path = state_dir / "checkpoints.db"
    if not path.exists():
        return 0
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            str(path), timeout=30.0, check_same_thread=False,
        )
        conn.execute("PRAGMA busy_timeout = 30000")
        tables = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'",
            ).fetchall()
        }
        if "checkpoints" not in tables and "writes" not in tables:
            return 0
        saver = SqliteSaver(conn)
        saver.delete_thread(thread_id)
        conn.commit()
        return 1
    except sqlite3.Error:
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
        return 0
    finally:
        if conn is not None:
            conn.close()


def retain(
    state_dir: str | Path,
    event_days: int,
    *,
    now: datetime | None = None,
    batch_size: int = BATCH_SIZE,
    pause_s: float = BATCH_PAUSE_S,
) -> RetentionResult:
    """Apply section 2.3 retention for one state directory."""
    root = Path(state_dir)
    db_path = root / "queue.db"
    if not db_path.exists():
        return RetentionResult()
    batch_size = max(1, int(batch_size))
    cutoff = _cutoff(now, int(event_days))

    conn = db.connect(db_path)
    try:
        tickets = conn.execute(
            "SELECT id, state, generation FROM tickets "
            "WHERE state IN ('done', 'failed', 'cancelled', 'split') AND updated_at <= ? "
            "ORDER BY updated_at ASC, rowid ASC",
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    events_deleted = 0
    sessions_deleted = 0
    handovers_deleted = 0
    threads_deleted = 0
    for row in tickets:
        ticket_id = str(row["id"])
        events_deleted += _delete_ticket_events(
            db_path, ticket_id, batch_size=batch_size, pause_s=pause_s,
        )
        if row["state"] not in ("done", "split"):
            continue
        sessions_deleted += _delete_prefixed_files(
            root / "sessions", ticket_id,
        )
        handovers_deleted += _delete_prefixed_files(
            root / "handovers", ticket_id,
        )
        threads_deleted += _delete_checkpoint_thread(
            root, f"{ticket_id}:{int(row['generation'])}",
        )
    return RetentionResult(
        events_deleted=events_deleted,
        session_files_deleted=sessions_deleted,
        handover_files_deleted=handovers_deleted,
        checkpoint_threads_deleted=threads_deleted,
    )


async def retention_loop(
    state_dir: str | Path,
    event_days: Any,
    *,
    interval_s: float = 24 * 60 * 60,
) -> None:
    """Run retention now and then every 24 hours until cancelled."""
    while True:
        try:
            days = event_days() if callable(event_days) else event_days
            await asyncio.to_thread(retain, state_dir, int(days))
        except Exception:
            logging.getLogger(__name__).exception("retention failed")
        await asyncio.sleep(interval_s)
