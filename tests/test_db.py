from __future__ import annotations

import json
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest

from factory_graph import db

# The schema of queue.py at commit bf754ef, copied verbatim.
OLD_SCHEMA = """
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

OLD_COLUMNS = (
    "id, title, details, repo, priority, state, checks_json, parent_id, depth, "
    "dedupe_key, created_at, updated_at, attempts, cancel_requested, "
    "question_json, answer_json, error, result_json, generation, crashes, "
    "waits, not_before, retry_requested"
)

# The live schema v1 columns, in PRAGMA table_info(tickets) order on a freshly
# created v1 database.
V1_COLUMNS = (
    "id", "title", "details", "repo", "priority", "state", "checks_json",
    "parent_id", "depth", "dedupe_key", "created_at", "updated_at", "attempts",
    "cancel_requested", "question_json", "answer_json", "error", "result_json",
    "generation", "crashes", "waits", "not_before", "retry_requested",
    "project_id", "kind", "template", "fields_json", "assumptions_json",
    "start", "pipeline_hash", "stage", "client_key",
)


def _schema(path: Path) -> list[tuple[str, str, str, str | None]]:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "ORDER BY type, name"
        ).fetchall()


def _insert_old(conn: sqlite3.Connection, **values) -> None:
    row = {
        "title": "", "details": "", "repo": None, "priority": "normal",
        "state": "queued", "checks_json": "[]", "parent_id": None, "depth": 0,
        "dedupe_key": None,
        "created_at": "2026-01-01T00:00:00.000000+00:00",
        "updated_at": "2026-01-01T00:00:00.000000+00:00",
        "attempts": 0, "cancel_requested": 0, "question_json": None,
        "answer_json": None, "error": None, "result_json": None,
        "generation": 0, "crashes": 0, "waits": 0, "not_before": None,
        "retry_requested": 0,
    }
    row.update(values)
    columns = [item.strip() for item in OLD_COLUMNS.split(",")]
    conn.execute(
        f"INSERT INTO tickets({OLD_COLUMNS}) VALUES "
        f"({', '.join('?' for _ in columns)})",
        [row[column] for column in columns],
    )


def _make_v0(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # File mode as written by the old queue, before db.open tightens it.
    path.touch(mode=0o644)
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEMA)
        question = json.dumps({
            "interrupt_id": "i-1", "kind": "ask",
            "question": "Which option?", "context": {"options": ["a", "b"]},
        })
        _insert_old(conn, id="t-q", title="queued", details="queued details",
                    repo="/repo/one", priority="high",
                    checks_json='["make test"]')
        _insert_old(conn, id="t-r", title="running", state="running",
                    attempts=2, crashes=1, repo="/repo/one")
        _insert_old(conn, id="t-n", title="waiting", state="needs_you",
                    question_json=question, result_json='{"step":1}')
        _insert_old(conn, id="t-f", title="failed", state="failed",
                    error="boom", retry_requested=1)
        _insert_old(conn, id="t-d", title="done", state="done",
                    result_json='{"ok":true}', generation=2)
        _insert_old(conn, id="t-c", title="cancelled", state="cancelled",
                    cancel_requested=1)
        _insert_old(conn, id="t-fu", title="follow up", priority="low",
                    parent_id="t-q", depth=1, dedupe_key="fu-1",
                    repo="/repo/one", checks_json='["make test"]')
        events = [
            ("t-q", "2026-01-01T00:00:01.000000+00:00", "created",
             '{"priority":"high"}'),
            ("t-r", "2026-01-01T00:00:02.000000+00:00", "claimed",
             '{"attempt":2,"reclaimed":true}'),
            ("t-n", "2026-01-01T00:00:03.000000+00:00", "needs_you",
             '{"question":{"kind":"ask"}}'),
            ("t-f", "2026-01-01T00:00:04.000000+00:00", "failed",
             '{"error":"boom"}'),
            ("t-d", "2026-01-01T00:00:05.000000+00:00", "done",
             '{"result":{"ok":true}}'),
        ]
        conn.executemany(
            "INSERT INTO events(ticket_id, at, kind, data) VALUES (?, ?, ?, ?)",
            events,
        )


def _insert_v1(conn: sqlite3.Connection, **values: object) -> None:
    row: dict[str, object] = {
        "title": "", "details": "", "repo": None, "priority": "normal",
        "state": "queued", "checks_json": "[]", "parent_id": None, "depth": 0,
        "dedupe_key": None,
        "created_at": "2026-02-01T00:00:00.000000+00:00",
        "updated_at": "2026-02-01T00:00:00.000000+00:00",
        "attempts": 0, "cancel_requested": 0, "question_json": None,
        "answer_json": None, "error": None, "result_json": None,
        "generation": 0, "crashes": 0, "waits": 0, "not_before": None,
        "retry_requested": 0, "project_id": None, "kind": "work",
        "template": "free", "fields_json": "{}", "assumptions_json": "[]",
        "start": "auto", "pipeline_hash": None, "stage": None,
        "client_key": None,
    }
    row.update(values)
    columns = ", ".join(V1_COLUMNS)
    placeholders = ", ".join("?" for _ in V1_COLUMNS)
    conn.execute(
        f"INSERT INTO tickets({columns}) VALUES ({placeholders})",
        [row[column] for column in V1_COLUMNS],
    )


def _make_v1(path: Path) -> None:
    """A real v1 database: the v0 schema chained through migration v1."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEMA)
        conn.executescript(db._MIGRATION_V1)
        _insert_v1(
            conn, id="t-q", title="queued", details="queued details",
            repo="/repo/one", priority="high", checks_json='["make test","make lint"]',
            project_id="p1", kind="research", template="research",
            fields_json='{"question":"why"}', assumptions_json='["assume a"]',
            start="now", pipeline_hash="hash-1", stage="build",
            client_key="ck-1",
        )
        _insert_v1(
            conn, id="t-r", title="running", state="running", parent_id="t-q",
            depth=1, dedupe_key="fu-1", priority="low", repo="/repo/one",
            project_id="p1", attempts=2, crashes=1, waits=3,
            not_before="2026-02-01T01:00:00.000000+00:00", retry_requested=1,
            pipeline_hash="hash-2", stage="verify",
        )
        _insert_v1(
            conn, id="t-n", title="waiting", state="needs_you",
            question_json='{"interrupt_id":"i-1","kind":"ask","question":"Q?"}',
            answer_json='{"interrupt_id":"i-1","text":"a"}',
            result_json='{"step":1}', generation=2,
        )
        _insert_v1(
            conn, id="t-f", title="failed", state="failed", error="boom",
            cancel_requested=1,
        )
        _insert_v1(
            conn, id="t-d", title="done", state="done",
            result_json='{"ok":true}', generation=3,
        )
        _insert_v1(conn, id="t-c", title="cancelled", state="cancelled",
                   cancel_requested=1)
        conn.execute(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("2026-02-01T00:00:01.000000+00:00", "p1", "t-q", None,
             "created", '{"priority":"high"}'),
        )
        conn.execute(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("2026-02-01T00:00:02.000000+00:00", "p1", "t-d", 7,
             "done", '{"result":{"ok":true}}'),
        )


def test_fresh_database_uses_wal_pragmas_and_private_modes(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    path = state / "queue.db"
    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == db.SCHEMA_VERSION == 2
        conn.execute("SELECT id FROM tickets LIMIT 1").fetchall()
    finally:
        conn.close()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_fresh_schema_equals_migrated_schema(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh" / "queue.db"
    db.open(fresh).close()
    old = tmp_path / "old" / "queue.db"
    _make_v0(old)
    db.open(old).close()
    assert _schema(fresh) == _schema(old)


def test_v0_migrates_with_every_row_kept_and_backup(tmp_path: Path) -> None:
    state = tmp_path / "state"
    path = state / "queue.db"
    _make_v0(path)
    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        rows = {
            row["id"]: row
            for row in conn.execute("SELECT * FROM tickets").fetchall()
        }
        assert set(rows) == {"t-q", "t-r", "t-n", "t-f", "t-d", "t-c", "t-fu"}
        assert rows["t-q"]["details"] == "queued details"
        assert rows["t-q"]["checks_json"] == '["make test"]'
        assert rows["t-q"]["priority"] == "high"
        assert rows["t-r"]["state"] == "running"
        assert rows["t-r"]["attempts"] == 2
        assert rows["t-r"]["crashes"] == 1
        assert json.loads(rows["t-n"]["question_json"]) == {
            "interrupt_id": "i-1", "kind": "ask",
            "question": "Which option?", "context": {"options": ["a", "b"]},
        }
        assert rows["t-n"]["result_json"] == '{"step":1}'
        assert rows["t-f"]["error"] == "boom"
        assert rows["t-f"]["retry_requested"] == 1
        assert rows["t-d"]["generation"] == 2
        assert rows["t-c"]["cancel_requested"] == 1
        assert rows["t-fu"]["parent_id"] == "t-q"
        assert rows["t-fu"]["depth"] == 1
        assert rows["t-fu"]["dedupe_key"] == "fu-1"
        for row in rows.values():
            assert row["project_id"] is None
            assert row["kind"] == "work"
            assert row["template"] == "free"
            assert row["fields_json"] == "{}"
            assert row["assumptions_json"] == "[]"
            assert row["start"] == "auto"
            assert row["pipeline_hash"] is None
            assert row["stage"] is None
            assert row["client_key"] is None

        events = conn.execute(
            "SELECT seq, at, project_id, ticket_id, run_id, kind, data "
            "FROM events ORDER BY seq"
        ).fetchall()
        assert [row["seq"] for row in events] == [1, 2, 3, 4, 5]
        assert [row["ticket_id"] for row in events] == [
            "t-q", "t-r", "t-n", "t-f", "t-d",
        ]
        assert [row["kind"] for row in events] == [
            "created", "claimed", "needs_you", "failed", "done",
        ]
        assert all(row["project_id"] is None for row in events)
        assert all(row["run_id"] is None for row in events)
        assert json.loads(events[1]["data"]) == {"attempt": 2, "reclaimed": True}
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "tickets", "events", "runs", "run_usage", "documents", "changes",
            "project_state", "jobs", "threads", "messages", "proposals", "merges",
        } <= tables
    finally:
        conn.close()

    backups = sorted((state / "backups").glob("queue-v0-*.db"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    with sqlite3.connect(backups[0]) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 0
        assert old.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 7
        columns = [row[1] for row in old.execute("PRAGMA table_info(events)")]
        assert columns == ["ticket_id", "at", "kind", "data"]


def test_crash_event_index_exists_and_is_used(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh" / "queue.db"
    db.open(fresh).close()
    with sqlite3.connect(fresh) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_events_crash'"
        ).fetchone()[0] == 1
        conn.execute("DROP INDEX idx_events_crash")
    # An existing v1 database gets the index on the next open.
    db.open(fresh).close()
    with sqlite3.connect(fresh) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT ticket_id, kind FROM events "
            "WHERE kind IN ('needs_secure', 'crash_secured') ORDER BY seq ASC"
        ).fetchall()
    assert any("idx_events_crash" in str(row) for row in plan), plan


def test_crash_event_index_failure_does_not_block_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state" / "queue.db"
    db.open(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX idx_events_crash")
    real = db.connect

    class FailingIndex:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: object) -> object:
            if "idx_events_crash" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return self._inner.execute(sql, *args)

        def close(self) -> None:
            self._inner.close()

    monkeypatch.setattr(db, "connect", lambda target: FailingIndex(real(target)))
    conn = db.open(path)
    conn.close()
    with sqlite3.connect(path) as check:
        assert check.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_events_crash'"
        ).fetchone()[0] == 0

    broken = tmp_path / "broken" / "queue.db"
    broken.parent.mkdir()
    with sqlite3.connect(broken) as old:
        old.executescript(db._SCHEMA_V0)
    monkeypatch.setattr(db, "connect", real)
    monkeypatch.setattr(db, "_MIGRATION_V1", "NOT VALID SQL;")
    with pytest.raises(sqlite3.OperationalError):
        db.open(broken)


def test_migration_twice_is_harmless(tmp_path: Path) -> None:
    state = tmp_path / "state"
    path = state / "queue.db"
    _make_v0(path)
    db.open(path).close()
    backups = list((state / "backups").glob("queue-v0-*.db"))
    assert len(backups) == 1
    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 7
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 5
    finally:
        conn.close()
    assert list((state / "backups").glob("queue-v0-*.db")) == backups


def test_newer_schema_is_refused_with_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "state" / "queue.db"
    db.open(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(db.DatabaseError) as excinfo:
        db.open(path)
    assert "this state was written by a newer version" in str(excinfo.value)
    assert isinstance(excinfo.value, db.SchemaVersionError)


def test_v2_file_is_refused_when_code_only_supports_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state" / "queue.db"
    db.open(path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    with pytest.raises(db.SchemaVersionError) as excinfo:
        db.open(path)
    assert "schema 2, supported 1" in str(excinfo.value)


def test_v0_without_retry_requested_migrates_on_first_open(tmp_path: Path) -> None:
    from factory_graph.queue import TicketQueue

    state = tmp_path / "state"
    state.mkdir()
    path = state / "queue.db"
    legacy = db._SCHEMA_V0.replace(
        "    not_before TEXT,\n    retry_requested INTEGER NOT NULL DEFAULT 0\n",
        "    not_before TEXT\n",
    )
    assert legacy != db._SCHEMA_V0
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy)
        conn.execute(
            "INSERT INTO tickets(id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (
                "t-old", "old",
                "2026-01-01T00:00:00.000000+00:00",
                "2026-01-01T00:00:00.000000+00:00",
            ),
        )
    queue = TicketQueue(state)
    added = queue.add("new")
    old = queue.get("t-old")
    assert old is not None and old.retry_requested is False
    assert queue.get(added.id).retry_requested is False
    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(tickets)")]
        assert "retry_requested" in columns
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_old_named_column_inserts_still_work(tmp_path: Path) -> None:
    path = tmp_path / "state" / "queue.db"
    db.open(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA busy_timeout = 30000")
        _insert_old(conn, id="t-legacy", title="legacy")
        conn.execute(
            "INSERT INTO events(ticket_id, at, kind, data) VALUES (?, ?, ?, ?)",
            ("t-legacy", "2026-01-01T00:00:06.000000+00:00", "note", '{"v":1}'),
        )
        conn.commit()
    conn = db.open(path)
    try:
        row = conn.execute(
            "SELECT * FROM tickets WHERE id = 't-legacy'"
        ).fetchone()
        assert row["title"] == "legacy"
        assert row["kind"] == "work"
        assert row["template"] == "free"
        assert row["fields_json"] == "{}"
        assert row["assumptions_json"] == "[]"
        assert row["start"] == "auto"
        event = conn.execute(
            "SELECT * FROM events WHERE ticket_id = 't-legacy'"
        ).fetchone()
        assert event["kind"] == "note"
        assert event["project_id"] is None
        assert event["run_id"] is None
        assert event["seq"] >= 1
    finally:
        conn.close()


def test_old_requests_table_keeps_rows_and_widens_kind_for_checks(tmp_path: Path) -> None:
    path = tmp_path / "state" / "queue.db"
    conn = db.open(path)
    conn.execute("DROP TABLE requests")
    conn.execute("""CREATE TABLE requests (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('ticket', 'change')),
        project_id TEXT NOT NULL,
        ticket_id TEXT,
        change_id INTEGER,
        title TEXT NOT NULL,
        body_json TEXT NOT NULL,
        client TEXT NOT NULL,
        digest TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'discarded')),
        created_at TEXT NOT NULL,
        decided_at TEXT
    ) STRICT""")
    conn.execute("CREATE INDEX idx_requests_project ON requests(project_id, state)")
    conn.execute(
        "INSERT INTO requests(id, kind, project_id, title, body_json, client, digest, "
        "state, created_at) VALUES (?, 'ticket', 'p1', 'Old', ?, 'c', 'd', 'pending', ?)",
        ("r-00000001", '{"template": "feature", "fields": {"description": "x"}}',
         "2026-01-01T00:00:00.000000+00:00"),
    )
    conn.commit()
    conn.close()

    reopened = db.open(path)
    try:
        assert reopened.execute("PRAGMA user_version").fetchone()[0] == 2
        rows = reopened.execute("SELECT id, kind, title FROM requests").fetchall()
        assert [tuple(row) for row in rows] == [("r-00000001", "ticket", "Old")]
        reopened.execute(
            "INSERT INTO requests(id, kind, project_id, title, body_json, client, digest, "
            "state, created_at) VALUES (?, 'checks', 'p1', '', ?, 'c', 'd2', 'pending', ?)",
            ("r-00000002", '{"checks": ["echo ok"], "base_checks": []}',
             "2026-01-01T00:00:00.000000+00:00"),
        )
        reopened.commit()
        kinds = [row[0] for row in reopened.execute("SELECT kind FROM requests ORDER BY id")]
        assert kinds == ["ticket", "checks"]
        indexes = {
            str(row[1]) for row in reopened.execute("PRAGMA index_list(requests)")
        }
        assert "idx_requests_project" in indexes
    finally:
        reopened.close()
    # Opening again is idempotent.
    again = db.open(path)
    try:
        assert again.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2
    finally:
        again.close()


def test_fresh_database_chains_to_v2_with_the_four_indexes(tmp_path: Path) -> None:
    path = tmp_path / "state" / "queue.db"
    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
        assert "phase" in columns
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tickets'"
        ).fetchone()[0]
        assert "'split'" in table_sql
        indexes = {
            row[1]: row for row in conn.execute("PRAGMA index_list(tickets)")
        }
        assert {
            "idx_tickets_parent_dedupe", "idx_tickets_client_key",
            "idx_tickets_project", "idx_tickets_children",
        } <= set(indexes)
        assert indexes["idx_tickets_parent_dedupe"][2] == 1
        assert indexes["idx_tickets_client_key"][2] == 1
        assert indexes["idx_tickets_children"][4] == 1
    finally:
        conn.close()
    assert not (tmp_path / "state" / "backups").exists()


def test_v1_migrates_with_every_row_and_column_and_backup_restores(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    path = state / "queue.db"
    _make_v1(path)
    with sqlite3.connect(path) as conn:
        info_before = conn.execute("PRAGMA table_info(tickets)").fetchall()
        assert tuple(row[1] for row in info_before) == V1_COLUMNS
        defs_before = {row[1]: row[2:] for row in info_before}
        rows_before = {
            row[0]: tuple(row)
            for row in conn.execute(
                f"SELECT {', '.join(V1_COLUMNS)} FROM tickets ORDER BY id"
            )
        }
        events_before = conn.execute(
            "SELECT seq, at, project_id, ticket_id, run_id, kind, data "
            "FROM events ORDER BY seq"
        ).fetchall()
        table_sql_before = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tickets'"
        ).fetchone()[0]

    conn = db.open(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        info_after = conn.execute("PRAGMA table_info(tickets)").fetchall()
        names_after = {row[1] for row in info_after}
        assert names_after == set(V1_COLUMNS) | {"phase", "plan"}
        defs_after = {row[1]: row[2:] for row in info_after}
        for column in V1_COLUMNS:
            assert defs_after[column] == defs_before[column], column
        assert defs_after["phase"] == ("TEXT", 1, "'work'", 0)
        rows_after = {}
        for row in conn.execute("SELECT * FROM tickets"):
            data = dict(row)
            assert data["phase"] == "work"
            rows_after[row["id"]] = tuple(data[column] for column in V1_COLUMNS)
        assert rows_after == rows_before
        events_after = [
            tuple(row)
            for row in conn.execute(
                "SELECT seq, at, project_id, ticket_id, run_id, kind, data "
                "FROM events ORDER BY seq"
            ).fetchall()
        ]
        assert events_after == events_before
        indexes = {
            row[1]: row for row in conn.execute("PRAGMA index_list(tickets)")
        }
        assert {
            "idx_tickets_parent_dedupe", "idx_tickets_client_key",
            "idx_tickets_project", "idx_tickets_children",
        } <= set(indexes)
    finally:
        conn.close()

    backups = sorted((state / "backups").glob("queue-v1-*.db"))
    assert len(backups) == 1
    backup = backups[0]
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    with sqlite3.connect(backup) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 1
        assert tuple(
            row[1] for row in old.execute("PRAGMA table_info(tickets)")
        ) == V1_COLUMNS
        assert old.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tickets'"
        ).fetchone()[0] == table_sql_before
        old_rows = {
            row[0]: tuple(row)
            for row in old.execute(
                f"SELECT {', '.join(V1_COLUMNS)} FROM tickets ORDER BY id"
            )
        }
        assert old_rows == rows_before
        assert old.execute("SELECT COUNT(*) FROM events").fetchone()[0] == len(
            events_before
        )

    # Opening a v2 database again is harmless and creates no new backup.
    again = db.open(path)
    try:
        assert again.execute("PRAGMA user_version").fetchone()[0] == 2
        assert again.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == len(
            rows_before
        )
    finally:
        again.close()
    assert sorted((state / "backups").glob("queue-v1-*.db")) == backups

    # The backup restores to a working v1 database: v1-shaped SQL runs on it,
    # and current code migrates it to v2 again when opened.
    restore = tmp_path / "restore"
    restore.mkdir()
    shutil.copyfile(backup, restore / "queue.db")
    with sqlite3.connect(restore / "queue.db") as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 1
        columns = {row[1] for row in old.execute("PRAGMA table_info(tickets)")}
        assert "phase" not in columns
        old.execute(
            "UPDATE tickets SET state = 'running', attempts = attempts + 1 "
            "WHERE id = 't-q' AND state = 'queued'"
        )
        old.execute(
            "INSERT INTO tickets(id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (
                "t-v1-new", "made by v1",
                "2026-02-02T00:00:00.000000+00:00",
                "2026-02-02T00:00:00.000000+00:00",
            ),
        )
        old.commit()
        assert old.execute(
            "SELECT attempts FROM tickets WHERE id = 't-q'"
        ).fetchone()[0] == 1
    restored = db.open(restore / "queue.db")
    try:
        assert restored.execute("PRAGMA user_version").fetchone()[0] == 2
        assert restored.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == (
            len(rows_before) + 1
        )
        assert restored.execute(
            "SELECT phase FROM tickets WHERE id = 't-v1-new'"
        ).fetchone()[0] == "work"
    finally:
        restored.close()
