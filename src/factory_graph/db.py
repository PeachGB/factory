"""Open the state database, check its schema version and migrate it."""
from __future__ import annotations

import fcntl
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

_LOCK_TIMEOUT_MS = 30000
SCHEMA_VERSION = 2

# Version 0: the schema of queue.py at commit bf754ef.
_SCHEMA_V0 = """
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

# Migration v0 -> v1, exactly as in ARCHITECTURE.md section 1.5.
_MIGRATION_V1 = """
-- v1
ALTER TABLE tickets ADD COLUMN project_id TEXT;
ALTER TABLE tickets ADD COLUMN kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'research', 'merge'));
ALTER TABLE tickets ADD COLUMN template TEXT NOT NULL DEFAULT 'free'
    CHECK (template IN ('free', 'feature', 'bug', 'refactor', 'research'));
ALTER TABLE tickets ADD COLUMN fields_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE tickets ADD COLUMN assumptions_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tickets ADD COLUMN start TEXT NOT NULL DEFAULT 'auto' CHECK (start IN ('auto', 'now', 'hold'));
ALTER TABLE tickets ADD COLUMN pipeline_hash TEXT;
ALTER TABLE tickets ADD COLUMN stage TEXT;
ALTER TABLE tickets ADD COLUMN client_key TEXT;
CREATE UNIQUE INDEX idx_tickets_client_key ON tickets(client_key) WHERE client_key IS NOT NULL;
CREATE INDEX idx_tickets_project ON tickets(project_id, state);

CREATE TABLE events_v1 (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    project_id TEXT,
    ticket_id TEXT,
    run_id INTEGER,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
) STRICT;
INSERT INTO events_v1(at, ticket_id, kind, data) SELECT at, ticket_id, kind, data FROM events ORDER BY rowid;
DROP TABLE events;
ALTER TABLE events_v1 RENAME TO events;
CREATE INDEX idx_events_ticket ON events(ticket_id, seq);
CREATE INDEX idx_events_run ON events(run_id, seq) WHERE run_id IS NOT NULL;

CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    key TEXT NOT NULL UNIQUE,              -- session id of an agent run; <ticket>-g<gen>-<node>-<n> otherwise
    node TEXT NOT NULL,
    agent TEXT,                            -- agent id; NULL for engine nodes
    role TEXT,                             -- base role
    round INTEGER NOT NULL DEFAULT 0,
    tree TEXT,
    state TEXT NOT NULL CHECK (state IN ('running', 'ok', 'failed', 'limit', 'timeout', 'interrupted')),
    resumes INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    model TEXT,
    handovers_json TEXT NOT NULL DEFAULT '[]',
    output_json TEXT,                      -- validated Plan / Verdict / Report, or the checks result
    error TEXT
) STRICT;
CREATE INDEX idx_runs_ticket ON runs(ticket_id, id);

CREATE TABLE run_usage (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    model TEXT NOT NULL,                   -- provider/model
    calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, model)
) STRICT;

CREATE TABLE documents (                   -- immutable pipeline bundles, by content hash
    hash TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'applied', 'moved')),
    effect TEXT CHECK (effect IN ('added', 'reopened', 'new_ticket')),
    new_ticket_id TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
) STRICT;
CREATE INDEX idx_changes_ticket ON changes(ticket_id, state);

CREATE TABLE project_state (
    project_id TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT
) STRICT;

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,                   -- j- + 8 hex
    kind TEXT NOT NULL CHECK (kind IN ('chat', 'preflight')),
    project_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    input_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    usage_json TEXT,
    created_at TEXT NOT NULL,
    ended_at TEXT
) STRICT;

CREATE TABLE threads (
    id TEXT PRIMARY KEY,                   -- c- + 8 hex
    project_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    model TEXT                            -- provider/model chosen for this chat; NULL means the chat role default
) STRICT;
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL REFERENCES threads(id),
    author TEXT NOT NULL CHECK (author IN ('user', 'factory')),
    text TEXT NOT NULL,
    job_id TEXT,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX idx_messages_thread ON messages(thread_id, id);
CREATE TABLE proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    kind TEXT NOT NULL,
    params_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'dismissed')),
    result_json TEXT
) STRICT;

CREATE TABLE merges (
    ticket_id TEXT PRIMARY KEY,            -- the ticket of kind 'merge'
    project_id TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    target_sha TEXT NOT NULL,              -- tips when prepared
    integration_sha TEXT NOT NULL,
    merge_sha TEXT,
    state TEXT NOT NULL DEFAULT 'preparing'
        CHECK (state IN ('preparing', 'ready', 'merged', 'stale', 'discarded')),
    updated_at TEXT NOT NULL
) STRICT;
PRAGMA user_version = 1;
"""

# Migration v1 -> v2: terminal state 'split' and the subdivide phase. The column
# list below was derived from PRAGMA table_info(tickets) on a real v1 database.
# v2 rebuilds the tickets table because SQLite cannot alter a CHECK constraint.
_MIGRATION_V2 = """
-- v2: terminal state 'split' and the subdivide phase
CREATE TABLE tickets_v2 (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    repo TEXT,
    project_id TEXT,
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('high', 'normal', 'low')),
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'needs_you', 'failed', 'done', 'cancelled', 'split')),
    kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'research', 'merge')),
    template TEXT NOT NULL DEFAULT 'free'
        CHECK (template IN ('free', 'feature', 'bug', 'refactor', 'research')),
    fields_json TEXT NOT NULL DEFAULT '{}',
    assumptions_json TEXT NOT NULL DEFAULT '[]',
    checks_json TEXT NOT NULL DEFAULT '[]',
    parent_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    dedupe_key TEXT,
    client_key TEXT,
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
    retry_requested INTEGER NOT NULL DEFAULT 0,
    start TEXT NOT NULL DEFAULT 'auto' CHECK (start IN ('auto', 'now', 'hold')),
    pipeline_hash TEXT,
    stage TEXT,
    phase TEXT NOT NULL DEFAULT 'work' CHECK (phase IN ('work', 'subdivide'))
) STRICT;
INSERT INTO tickets_v2(
    id, title, details, repo, project_id, priority, state, kind, template,
    fields_json, assumptions_json, checks_json, parent_id, depth, dedupe_key,
    client_key, created_at, updated_at, attempts, cancel_requested,
    question_json, answer_json, error, result_json, generation, crashes,
    waits, not_before, retry_requested, start, pipeline_hash, stage
) SELECT
    id, title, details, repo, project_id, priority, state, kind, template,
    fields_json, assumptions_json, checks_json, parent_id, depth, dedupe_key,
    client_key, created_at, updated_at, attempts, cancel_requested,
    question_json, answer_json, error, result_json, generation, crashes,
    waits, not_before, retry_requested, start, pipeline_hash, stage
FROM tickets;
DROP TABLE tickets;
ALTER TABLE tickets_v2 RENAME TO tickets;
CREATE UNIQUE INDEX idx_tickets_parent_dedupe ON tickets(parent_id, dedupe_key)
    WHERE parent_id IS NOT NULL AND dedupe_key IS NOT NULL;
CREATE UNIQUE INDEX idx_tickets_client_key ON tickets(client_key) WHERE client_key IS NOT NULL;
CREATE INDEX idx_tickets_project ON tickets(project_id, state);
CREATE INDEX idx_tickets_children ON tickets(parent_id, state) WHERE parent_id IS NOT NULL;
PRAGMA user_version = 2;
"""


class DatabaseError(Exception):
    """The database cannot be opened at this schema version."""


class SchemaVersionError(DatabaseError):
    """The database was written by a newer version than this code knows."""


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


def now() -> str:
    """The timestamp of every row: UTC, comparable as text."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: str | Path) -> sqlite3.Connection:
    """Open one connection with the pragmas and row factory every caller expects."""
    conn = sqlite3.connect(path, timeout=_LOCK_TIMEOUT_MS / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {_LOCK_TIMEOUT_MS}")
    return conn


def _statements(script: str) -> list[str]:
    """Split a SQL script into complete statements without breaking comments."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in script.splitlines(keepends=True):
        buffer.append(line)
        joined = "".join(buffer)
        if sqlite3.complete_statement(joined):
            statement = joined.strip()
            if statement:
                statements.append(statement)
            buffer = []
    tail = "".join(buffer).strip()
    if tail:
        statements.append(tail)
    return statements


def _backup(conn: sqlite3.Connection, state_dir: Path, version: int) -> Path:
    backups = state_dir / "backups"
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(backups, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = backups / f"queue-v{version}-{stamp}.db"
    counter = 1
    while destination.exists():
        destination = backups / f"queue-v{version}-{stamp}-{counter}.db"
        counter += 1
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        target = sqlite3.connect(destination, isolation_level=None)
        try:
            conn.backup(target)
        finally:
            target.close()
        os.chmod(destination, 0o600)
    except BaseException:
        try:
            destination.unlink()
        except OSError:
            pass
        raise
    return destination


def _run_in_transaction(conn: sqlite3.Connection, scripts: list[str]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for script in scripts:
            for statement in _statements(script):
                conn.execute(statement)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _ensure_retry_column(conn: sqlite3.Connection) -> None:
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(tickets)").fetchall()
    }
    if "retry_requested" not in columns:
        _run_in_transaction(
            conn,
            ["ALTER TABLE tickets ADD COLUMN retry_requested INTEGER NOT NULL DEFAULT 0"],
        )


def _ensure_plan_column(conn: sqlite3.Connection) -> None:
    """A plan is kept as a research ticket with this mark: its CHECKs do not know the kind, and an older version
    of the factory can still open the file."""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(tickets)").fetchall()}
    if columns and "plan" not in columns:
        _run_in_transaction(conn, ["ALTER TABLE tickets ADD COLUMN plan INTEGER NOT NULL DEFAULT 0"])


def _ensure_thread_model_column(conn: sqlite3.Connection) -> None:
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(threads)").fetchall()
    }
    if columns and "model" not in columns:
        _run_in_transaction(
            conn,
            ["ALTER TABLE threads ADD COLUMN model TEXT"],
        )


_BRANCH_MERGES_TABLE = """
CREATE TABLE IF NOT EXISTS branch_merges (
    ticket_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    target_branch TEXT NOT NULL, target_sha TEXT NOT NULL,   -- the tip seen; after `finished`, the tip inside merge_sha
    start_sha TEXT NOT NULL,                                 -- where the ticket's worktree starts
    sources_json TEXT NOT NULL,                              -- [{"name": ..., "sha": ..., "inside": ...}] in the user's order
    merge_sha TEXT,
    state TEXT NOT NULL DEFAULT 'preparing' CHECK (state IN ('preparing','ready','merged','stale','discarded')),
    updated_at TEXT NOT NULL
) STRICT
"""


def _ensure_branch_merges_table(conn: sqlite3.Connection) -> None:
    conn.execute(_BRANCH_MERGES_TABLE)


_REQUESTS_COLUMNS = """(
    id TEXT PRIMARY KEY,                 -- r- and 8 hex digits
    kind TEXT NOT NULL CHECK (kind IN ('ticket', 'change', 'checks')),
    project_id TEXT NOT NULL,
    ticket_id TEXT,                      -- change: its target. ticket: the ticket made by the confirm
    change_id INTEGER,
    title TEXT NOT NULL,                 -- change: title of the target when it was filed
    body_json TEXT NOT NULL,             -- {"template", "fields"}, {"text"} or {"checks", "base_checks"}
    client TEXT NOT NULL,                -- self-declared name, display only
    digest TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'discarded')),
    created_at TEXT NOT NULL,
    decided_at TEXT
) STRICT"""


def _requests_table_sql(name: str) -> str:
    return f"CREATE TABLE {name} " + _REQUESTS_COLUMNS


def _ensure_requests_table(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE TABLE IF NOT EXISTS requests {_REQUESTS_COLUMNS}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_project ON requests(project_id, state)")


def _widen_requests_kind(conn: sqlite3.Connection) -> None:
    """Let `requests` hold kind 'checks' on a database created before it existed.

    The table is rebuilt in one transaction, like the migration of 1.1: the rows stay and
    an older binary still reads them, because it never writes kind 'checks'.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'requests'"
    ).fetchone()
    if row is None or "'checks'" in str(row[0]):
        return
    _run_in_transaction(conn, [
        _requests_table_sql("requests_wide"),
        (
            "INSERT INTO requests_wide(id, kind, project_id, ticket_id, change_id, title, "
            "body_json, client, digest, state, created_at, decided_at) "
            "SELECT id, kind, project_id, ticket_id, change_id, title, body_json, client, "
            "digest, state, created_at, decided_at FROM requests"
        ),
        "DROP TABLE requests",
        "ALTER TABLE requests_wide RENAME TO requests",
        "CREATE INDEX IF NOT EXISTS idx_requests_project ON requests(project_id, state)",
    ])


def _ensure_crash_index(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_crash ON events(seq, kind, ticket_id) "
            "WHERE kind IN ('needs_secure', 'crash_secured')"
        )
    except sqlite3.OperationalError:
        # The index only adds speed; a full disk must not stop the app opening.
        pass


def open(path: str | Path) -> sqlite3.Connection:
    """Open the database at `path`, creating or migrating it to the current schema."""
    db_path = Path(path)
    state_dir = db_path.parent
    with state_init_lock(state_dir):
        fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(db_path, 0o600)
        conn = connect(db_path)
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            current = str(row[0]).lower() if row else ""
            if current != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise SchemaVersionError(
                    "this state was written by a newer version "
                    f"(schema {version}, supported {SCHEMA_VERSION})",
                )
            if version < 0:
                raise DatabaseError(f"invalid schema version: {version}")
            if version == 0:
                fresh = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
                ).fetchone()[0] == 0
                if fresh:
                    _run_in_transaction(conn, [_SCHEMA_V0, _MIGRATION_V1, _MIGRATION_V2])
                    version = SCHEMA_VERSION
                else:
                    _backup(conn, state_dir, 0)
                    _ensure_retry_column(conn)
                    _run_in_transaction(conn, [_MIGRATION_V1])
                    version = 1
            if version == 1:
                _backup(conn, state_dir, 1)
                _run_in_transaction(conn, [_MIGRATION_V2])
                version = 2
            elif version == SCHEMA_VERSION:
                _ensure_retry_column(conn)
            _ensure_plan_column(conn)
            _ensure_thread_model_column(conn)
            _ensure_branch_merges_table(conn)
            _ensure_requests_table(conn)
            _widen_requests_kind(conn)
            _ensure_crash_index(conn)
        finally:
            conn.close()
        os.chmod(db_path, 0o600)
        for suffix in ("-wal", "-shm"):
            extra = db_path.with_name(db_path.name + suffix)
            if extra.exists():
                os.chmod(extra, 0o600)
    return connect(db_path)
