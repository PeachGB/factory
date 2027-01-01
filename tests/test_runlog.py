from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from factory_graph.contracts import Progress, Usage
from factory_graph.runlog import Recorder
from factory_graph.secrets import SecretStore

_SCHEMA = """
CREATE TABLE tickets (id TEXT PRIMARY KEY, project_id TEXT, stage TEXT);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    project_id TEXT,
    ticket_id TEXT,
    run_id INTEGER,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
) STRICT;

CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    key TEXT NOT NULL UNIQUE,
    node TEXT NOT NULL,
    agent TEXT,
    role TEXT,
    round INTEGER NOT NULL DEFAULT 0,
    tree TEXT,
    state TEXT NOT NULL CHECK (state IN ('running', 'ok', 'failed', 'limit', 'timeout', 'interrupted')),
    resumes INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    model TEXT,
    handovers_json TEXT NOT NULL DEFAULT '[]',
    output_json TEXT,
    error TEXT
) STRICT;
CREATE INDEX idx_runs_ticket ON runs(ticket_id, id);

CREATE TABLE run_usage (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    model TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, model)
) STRICT;
"""


def _db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    conn.close()


def _recorder(tmp_path: Path, secrets: SecretStore | None = None) -> Recorder:
    path = tmp_path / "queue.db"
    _db(path)
    return Recorder(path, secrets)


def _rows(path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _start(rec: Recorder, key: str = "t1-g0-build-1-0", ticket_id: str = "t1") -> int:
    return rec.run_started(
        key=key, ticket_id=ticket_id, generation=0, node="build",
        agent="agent-b", role="build", round=1, tree="abc123",
    )


def test_run_started_finished_resume_and_run_events(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    run_id = _start(rec)
    assert run_id > 0
    rows = _rows(path, "SELECT * FROM runs WHERE id = ?", (run_id,))
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "running" and row["resumes"] == 0
    assert row["node"] == "build" and row["role"] == "build"
    assert row["ended_at"] is None
    events = _rows(path, "SELECT * FROM events WHERE run_id = ?", (run_id,))
    assert [e["kind"] for e in events] == ["run_started"]
    started = json.loads(events[0]["data"])
    assert started["id"] == run_id and started["state"] == "running"
    assert started["node"] == "build" and started["usage"] == []

    rec.progress(Progress("t1-g0-build-1-0", "text", {"text": "hola"}))
    rec.progress(Progress("t1-g0-build-1-0", "tool", {
        "name": "list_dir", "args": {"path": "."}, "ok": True,
        "result": ".", "ms": 3,
    }))
    rec.run_finished(
        "t1-g0-build-1-0", state="ok", model="p/m",
        handovers=("a -> b: limit",), output={"summary": "listo"},
        error=None, usage=Usage(input_tokens=10, output_tokens=5, cache_read_tokens=2),
    )
    rows = _rows(path, "SELECT * FROM runs WHERE id = ?", (run_id,))
    assert rows[0]["state"] == "ok" and rows[0]["ended_at"] is not None
    assert rows[0]["model"] == "p/m"
    assert json.loads(rows[0]["handovers_json"]) == ["a -> b: limit"]
    assert json.loads(rows[0]["output_json"]) == {"summary": "listo"}
    usage = _rows(path, "SELECT * FROM run_usage WHERE run_id = ?", (run_id,))
    assert len(usage) == 1
    assert usage[0]["model"] == "p/m" and usage[0]["calls"] == 1
    assert (usage[0]["input_tokens"], usage[0]["output_tokens"],
            usage[0]["cache_read_tokens"]) == (10, 5, 2)
    events = _rows(path, "SELECT * FROM events WHERE run_id = ? ORDER BY seq", (run_id,))
    assert [e["kind"] for e in events] == [
        "run_started", "text", "tool", "run_finished",
    ]
    assert events[1]["ticket_id"] == "t1"
    finished = json.loads(events[-1]["data"])
    assert finished["state"] == "ok" and finished["output"] == {"summary": "listo"}
    assert finished["usage"][0]["model"] == "p/m"
    assert finished["usage"][0]["input_tokens"] == 10

    again = _start(rec)
    assert again == run_id
    rows = _rows(path, "SELECT * FROM runs")
    assert len(rows) == 1 and rows[0]["resumes"] == 1
    assert rows[0]["state"] == "running" and rows[0]["ended_at"] is None
    events = _rows(path, "SELECT * FROM events WHERE kind = 'run_started' ORDER BY seq")
    assert len(events) == 2
    assert json.loads(events[-1]["data"])["resumes"] == 1
    rec.close()


def test_usage_progress_accumulates_and_wins_over_result_usage(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    run_id = _start(rec, key="base")
    rec.progress(Progress("base.h1", "usage", {
        "model": "p/m", "input_tokens": 10, "output_tokens": 3,
        "cache_read_tokens": 1,
    }))
    rec.progress(Progress("base.h2", "usage", {
        "model": "p/m", "input_tokens": 7, "output_tokens": 2,
        "cache_read_tokens": 0,
    }))
    rec.run_finished(
        "base", state="ok", model="p/m",
        usage=Usage(input_tokens=999, output_tokens=999, cache_read_tokens=999),
    )
    rec.close()
    usage = _rows(path, "SELECT * FROM run_usage WHERE run_id = ?", (run_id,))
    assert len(usage) == 1
    assert usage[0]["model"] == "p/m" and usage[0]["calls"] == 2
    assert (usage[0]["input_tokens"], usage[0]["output_tokens"],
            usage[0]["cache_read_tokens"]) == (17, 5, 1)
    finished = _rows(path, "SELECT data FROM events WHERE kind = 'run_finished'")
    assert json.loads(finished[0]["data"])["usage"] == [{
        "model": "p/m", "calls": 2, "input_tokens": 17,
        "output_tokens": 5, "cache_read_tokens": 1,
    }]


def test_caps_redaction_and_canary_absent_from_database(tmp_path: Path) -> None:
    canary = "sk-canary-0123456789abcdef"
    rec = _recorder(tmp_path, SecretStore({"OPENCODE_API_KEY": canary}))
    path = tmp_path / "queue.db"
    run_id = _start(rec)
    rec.progress(Progress("t1-g0-build-1-0", "text", {
        "text": "prefix " + canary + " " + ("é" * 10_000),
    }))
    rec.progress(Progress("t1-g0-build-1-0", "tool", {
        "name": "run_command",
        "args": {"command": "echo " + canary + " " + ("x" * 5000)},
        "ok": False,
        "note": "note " + canary,
        "result": "HEAD " + canary + " " + ("y" * 10_000) + " TAIL",
        "ms": 12,
    }))
    rec.event("checks", {
        "passed": True, "exit_code": 0, "timed_out": False,
        "commands": ["pytest"], "output": "Z" * 20_000,
    }, ticket_id="t1", run_id=run_id)
    rec.event("huge", {"body": "Q" * 70_000}, ticket_id="t1")
    rec.progress(Progress("t1-g0-build-1-0", "usage", {
        "model": "p/m", "input_tokens": 1, "output_tokens": 1,
        "cache_read_tokens": 0,
    }))
    rec.run_finished(
        "t1-g0-build-1-0", state="ok", model="p/" + canary,
        handovers=("a -> b: " + canary,), output={"summary": "ok " + canary},
        error="boom " + canary,
    )
    rec.close()

    for candidate in path.parent.glob("queue.db*"):
        assert canary.encode() not in candidate.read_bytes()

    rows = _rows(path, "SELECT kind, data FROM events WHERE ticket_id = 't1' ORDER BY seq")
    by_kind: dict[str, list[dict]] = {}
    for row in rows:
        by_kind.setdefault(row["kind"], []).append(json.loads(row["data"]))
    text = by_kind["text"][0]["text"]
    assert "[REDACTED:OPENCODE_API_KEY]" in text
    assert len(text.encode("utf-8")) <= 4 * 1024

    tool = by_kind["tool"][0]
    args_json = json.dumps(tool["args"], ensure_ascii=False, separators=(",", ":"))
    assert len(args_json.encode("utf-8")) <= 2 * 1024
    result = tool["result"]
    assert "HEAD" in result and "TAIL" in result
    assert "[... truncated ...]" in result
    assert len(result.encode("utf-8")) <= 4 * 1024
    assert "[REDACTED:OPENCODE_API_KEY]" in tool["note"]

    checks = by_kind["checks"][0]
    assert len(checks["output"].encode("utf-8")) <= 16 * 1024
    assert by_kind["huge"][0] == {"truncated": True}

    run_row = _rows(path, "SELECT * FROM runs WHERE id = ?", (run_id,))[0]
    assert "[REDACTED:OPENCODE_API_KEY]" in run_row["error"]
    assert "[REDACTED:OPENCODE_API_KEY]" in run_row["model"]
    assert "[REDACTED:OPENCODE_API_KEY]" in run_row["handovers_json"]
    assert "[REDACTED:OPENCODE_API_KEY]" in run_row["output_json"]


def test_per_run_limit_gives_2000_events_and_one_notice(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    run_id = _start(rec)
    for index in range(2005):
        rec.progress(Progress("t1-g0-build-1-0", "tool", {
            "name": "list_dir", "args": {"path": "."}, "ok": True,
            "result": "ok", "ms": 0,
        }))
    rec.close()
    rows = _rows(path, "SELECT kind, data FROM events WHERE run_id = ? ORDER BY seq", (run_id,))
    tool_events = [r for r in rows if r["kind"] == "tool"]
    text_events = [r for r in rows if r["kind"] == "text"]
    assert len(tool_events) == 2000
    assert len(text_events) == 1
    assert json.loads(text_events[0]["data"]) == {"text": "[log limit reached]"}


def test_buffering_flush_interval_auto_flush_and_threads(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    run_id = _start(rec)
    # Run records flush immediately.
    assert len(_rows(path, "SELECT * FROM events WHERE run_id = ?", (run_id,))) == 1

    rec.event("notice", {
        "level": "info", "code": "ticket_done", "params": {},
    }, ticket_id="t1")
    assert len(_rows(path, "SELECT * FROM events WHERE ticket_id = 't1'")) == 1
    rec.flush()
    assert len(_rows(path, "SELECT * FROM events WHERE ticket_id = 't1'")) == 2

    for _ in range(50):
        rec.event("notice", {
            "level": "info", "code": "ticket_done", "params": {},
        }, ticket_id="t1")
    assert len(_rows(path, "SELECT * FROM events WHERE ticket_id = 't1'")) == 52

    rec.event("notice", {
        "level": "info", "code": "ticket_done", "params": {},
    }, ticket_id="t1")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if len(_rows(path, "SELECT * FROM events WHERE ticket_id = 't1'")) == 53:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("buffered event was not flushed within 2 seconds")

    errors: list[BaseException] = []

    def worker(prefix: int) -> None:
        try:
            for index in range(30):
                kind = "text" if (prefix + index) % 2 else "tool"
                if kind == "text":
                    data = {"text": f"{prefix}-{index}"}
                else:
                    data = {
                        "name": "list_dir", "args": {"path": "."},
                        "ok": True, "result": "ok", "ms": 0,
                    }
                rec.progress(Progress("t1-g0-build-1-0", kind, data))
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    rec.close()
    rows = _rows(
        path,
        "SELECT * FROM events WHERE run_id = ? AND kind IN ('tool', 'text')",
        (run_id,),
    )
    assert len(rows) == 180


def test_interrupt_running_only_touches_running_runs_of_ticket(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    first = _start(rec, key="a", ticket_id="t1")
    _start(rec, key="b", ticket_id="t1")
    rec.run_finished("b", state="ok", model="m")
    third = _start(rec, key="c", ticket_id="t2")
    rec.interrupt_running("t1")
    rec.close()
    rows = {row["id"]: row for row in _rows(path, "SELECT * FROM runs")}
    assert rows[first]["state"] == "interrupted"
    assert rows[first]["ended_at"] is not None
    assert rows[first]["error"] is None
    assert third in rows and rows[third]["state"] == "running"
    assert rows[third]["ended_at"] is None
    by_key = {row["key"]: row for row in rows.values()}
    assert by_key["b"]["state"] == "ok"


def test_constructor_does_not_migrate_and_errors_are_swallowed(
    tmp_path: Path, caplog,
) -> None:
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    rec = Recorder(path)
    conn = sqlite3.connect(path)
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    assert tables == set()
    assert version == 0

    assert rec.run_started(
        key="k", ticket_id="t", generation=0, node="n",
        agent=None, role=None, round=0, tree=None,
    ) == 0
    rec.progress(Progress("k", "text", {"text": "x"}))
    rec.event("notice", {"level": "info", "code": "x", "params": {}})
    rec.run_finished("k", state="ok", model="m", usage=Usage())
    rec.interrupt_running("t")
    rec.flush()
    rec.close()
    assert "runlog" in caplog.text


def test_failed_flush_rolls_back_buffered_events_and_keeps_recorder_usable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.db"
    _db(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TRIGGER fail_boom BEFORE INSERT ON events "
            "WHEN NEW.kind = 'boom' BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
    rec = Recorder(path)
    rec.event("notice", {
        "level": "info", "code": "ticket_done", "params": {"marker": "first"},
    }, ticket_id="t1")
    rec.event("boom", {"marker": "boom"}, ticket_id="t1")
    rec.flush()
    rec.event("notice", {
        "level": "info", "code": "ticket_done", "params": {"marker": "later"},
    }, ticket_id="t1")
    rec.flush()
    rec.close()
    rows = _rows(path, "SELECT kind, data FROM events WHERE ticket_id = 't1'")
    assert [row["kind"] for row in rows] == ["notice"]
    assert json.loads(rows[0]["data"])["params"]["marker"] == "later"


def test_failed_run_finished_rolls_back_and_keeps_recorder_usable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.db"
    _db(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TRIGGER fail_bad_finish BEFORE INSERT ON events "
            "WHEN NEW.kind = 'run_finished' AND NEW.data LIKE '%\"model\":\"bad\"%' "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
    rec = Recorder(path)
    run_id = _start(rec, key="k")
    rec.run_finished("k", state="ok", model="bad")
    rec.run_finished("k", state="ok", model="m")
    rec.close()
    row = _rows(path, "SELECT state, model FROM runs WHERE id = ?", (run_id,))[0]
    assert row["state"] == "ok" and row["model"] == "m"
    finished = _rows(path, "SELECT kind FROM events WHERE run_id = ?", (run_id,))
    assert [event["kind"] for event in finished].count("run_finished") == 1


def test_failed_interrupt_running_rolls_back_and_keeps_recorder_usable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.db"
    _db(path)
    rec = Recorder(path)
    first = _start(rec, key="a", ticket_id="t1")
    second = _start(rec, key="b", ticket_id="t1")
    rec._conn.execute(
        "CREATE TRIGGER fail_interrupt BEFORE UPDATE ON runs "
        "WHEN OLD.state = 'running' BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    rec.interrupt_running("t1")
    rec._conn.execute("DROP TRIGGER fail_interrupt")
    rec.interrupt_running("t1")
    rec.close()
    rows = {
        row["id"]: row
        for row in _rows(path, "SELECT id, state, ended_at FROM runs")
    }
    assert rows[first]["state"] == "interrupted"
    assert rows[second]["state"] == "interrupted"
    assert rows[first]["ended_at"] is not None
    assert rows[second]["ended_at"] is not None


def test_events_of_a_ticket_carry_its_project_and_stage_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    _db(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO tickets(id, project_id) VALUES ('t-1', 'web')")
    recorder = Recorder(path)
    recorder.event("stage", {"node": "build", "round": 1}, ticket_id="t-1")
    recorder.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT project_id FROM events").fetchall() == [("web",)]
        assert conn.execute("SELECT stage FROM tickets").fetchall() == [("build",)]


def test_the_tree_of_a_running_run_follows_the_work_and_survives_a_resume(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    path = tmp_path / "queue.db"
    key = "t1-g0-build-1-0"

    def tree() -> str:
        return _rows(path, "SELECT tree FROM runs WHERE key = ?", (key,))[0]["tree"]

    _start(rec)
    rec.progress(Progress(f"{key}.h1", "tree", {"tree": "def456"}))
    assert tree() == "def456"
    rec.run_started(
        key=key, ticket_id="t1", generation=0, node="build", agent="a", role="build", round=1, tree=None,
    )
    assert tree() == "def456"
    rec.run_finished(key, state="ok")
    rec.progress(Progress(key, "tree", {"tree": "late"}))
    assert tree() == "def456"
    rec.close()
    assert "tree" not in {row["kind"] for row in _rows(path, "SELECT kind FROM events")}
