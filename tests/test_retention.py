from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

from factory_graph import retention
from factory_graph.queue import TicketQueue


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _old(days: int = 40) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.isoformat(timespec="microseconds")


def _make_checkpoints(state: Path, threads: dict[str, int]) -> None:
    conn = sqlite3.connect(str(state / "checkpoints.db"))
    try:
        saver = SqliteSaver(conn)
        saver.setup()
        for thread_id, count in threads.items():
            for index in range(count):
                conn.execute(
                    "INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, "
                    "parent_checkpoint_id, type, checkpoint, metadata) "
                    "VALUES (?, '', ?, NULL, 'json', ?, ?)",
                    (thread_id, f"c{index}", b"{}", b"{}"),
                )
                conn.execute(
                    "INSERT INTO writes(thread_id, checkpoint_ns, checkpoint_id, "
                    "task_id, task_path, idx, channel, type, value) "
                    "VALUES (?, '', ?, 'task', '', 0, 'ch', 'json', ?)",
                    (thread_id, f"c{index}", b"1"),
                )
        conn.commit()
    finally:
        conn.close()


def _checkpoint_threads(state: Path) -> set[str]:
    conn = sqlite3.connect(str(state / "checkpoints.db"))
    try:
        rows = conn.execute("SELECT DISTINCT thread_id FROM checkpoints").fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def test_retention_keeps_runs_and_recent_events(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    old_done = queue.add("old done", project_id="p")
    old_failed = queue.add("old failed", project_id="p")
    recent_done = queue.add("recent done", project_id="p")

    with queue._connect(immediate=True) as conn:
        conn.execute(
            "UPDATE tickets SET state = 'done', updated_at = ?, generation = 2 WHERE id = ?",
            (_old(), old_done.id),
        )
        conn.execute(
            "UPDATE tickets SET state = 'failed', updated_at = ?, generation = 1 WHERE id = ?",
            (_old(), old_failed.id),
        )
        conn.execute(
            "UPDATE tickets SET state = 'done', updated_at = ? WHERE id = ?",
            (_now(), recent_done.id),
        )
        old_rows = []
        for kind in ("tool", "text", "usage", "try"):
            for index in range(3):
                old_rows.append((
                    _now(), "p", old_done.id, None, kind, '{"x":1}',
                ))
        old_rows.append((_now(), "p", old_done.id, None, "created", "{}"))
        old_rows.append((_now(), "p", old_done.id, None, "done", "{}"))
        old_rows.append((_now(), "p", old_failed.id, None, "tool", "{}"))
        old_rows.append((_now(), "p", old_failed.id, None, "failed", "{}"))
        old_rows.append((_now(), "p", recent_done.id, None, "tool", "{}"))
        conn.executemany(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            old_rows,
        )
        conn.execute(
            "INSERT INTO runs(ticket_id, generation, key, node, agent, role, round, "
            "tree, state, resumes, started_at, ended_at, model, handovers_json, "
            "output_json, error) VALUES (?, 2, ?, 'build', NULL, 'build', 0, NULL, "
            "'ok', 0, ?, ?, 'm', '[]', NULL, NULL)",
            (old_done.id, f"{old_done.id}-key", _now(), _now()),
        )
        run_id = conn.execute(
            "SELECT id FROM runs WHERE ticket_id = ?", (old_done.id,),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO run_usage(run_id, model, calls, input_tokens, output_tokens, "
            "cache_read_tokens) VALUES (?, 'm', 1, 2, 3, 4)",
            (run_id,),
        )

    sessions = state / "sessions"
    sessions.mkdir(mode=0o700)
    handovers = state / "handovers"
    handovers.mkdir(mode=0o700)
    (sessions / f"{old_done.id}-g2-build-x-0.json").write_text("{}")
    (sessions / f"{old_done.id}-g2-build-x-0.h1.json").write_text("{}")
    (handovers / f"{old_done.id}-g2-build-x-0.json").write_text("{}")
    (sessions / f"{recent_done.id}-g0-build-x-0.json").write_text("{}")
    (handovers / f"{recent_done.id}-g0-build-x-0.json").write_text("{}")
    (sessions / f"{old_failed.id}-g1-build-x-0.json").write_text("{}")
    _make_checkpoints(state, {
        f"{old_done.id}:2": 2,
        f"{recent_done.id}:0": 1,
        f"{old_failed.id}:1": 1,
    })

    result = retention.retain(state, 30)
    assert result.events_deleted == 13
    remaining = queue.read_events(0, 1000)
    kinds = [(event.ticket_id, event.kind) for event in remaining]
    assert (old_done.id, "tool") not in kinds
    assert (old_done.id, "text") not in kinds
    assert (old_done.id, "usage") not in kinds
    assert (old_done.id, "try") not in kinds
    assert (old_done.id, "created") in kinds
    assert (old_done.id, "done") in kinds
    assert (old_failed.id, "failed") in kinds
    assert (old_failed.id, "tool") not in kinds
    assert (recent_done.id, "tool") in kinds

    with queue._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM run_usage").fetchone()[0] == 1

    assert not (sessions / f"{old_done.id}-g2-build-x-0.json").exists()
    assert not (sessions / f"{old_done.id}-g2-build-x-0.h1.json").exists()
    assert not (handovers / f"{old_done.id}-g2-build-x-0.json").exists()
    assert (sessions / f"{recent_done.id}-g0-build-x-0.json").exists()
    assert (handovers / f"{recent_done.id}-g0-build-x-0.json").exists()
    # Failed tickets keep their sessions; only done tickets lose them.
    assert (sessions / f"{old_failed.id}-g1-build-x-0.json").exists()
    assert _checkpoint_threads(state) == {
        f"{recent_done.id}:0", f"{old_failed.id}:1",
    }


def test_retention_deletes_large_event_set_in_batches(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("big", project_id="p")
    with queue._connect(immediate=True) as conn:
        conn.execute(
            "UPDATE tickets SET state = 'done', updated_at = ? WHERE id = ?",
            (_old(), ticket.id),
        )
        conn.executemany(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, 'p', ?, NULL, 'tool', '{}')",
            [(_now(), ticket.id) for _ in range(260)],
        )
        conn.execute(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, 'p', ?, NULL, 'done', '{}')",
            (_now(), ticket.id),
        )
    result = retention.retain(state, 30, batch_size=50, pause_s=0)
    assert result.events_deleted == 260
    remaining = queue.read_events(0, 1000)
    assert [event.kind for event in remaining] == ["created", "done"]


def test_retention_handles_missing_database_and_files(tmp_path: Path) -> None:
    result = retention.retain(tmp_path / "nothing", 30)
    assert result.events_deleted == 0
    assert result.checkpoint_threads_deleted == 0


def test_retention_treats_split_like_done_for_events_sessions_and_checkpoints(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    old_split = queue.add("old split", project_id="p")
    recent_split = queue.add("recent split", project_id="p")
    with queue._connect(immediate=True) as conn:
        conn.execute(
            "UPDATE tickets SET state = 'split', updated_at = ?, generation = 3 WHERE id = ?",
            (_old(), old_split.id),
        )
        conn.execute(
            "UPDATE tickets SET state = 'split', updated_at = ? WHERE id = ?",
            (_now(), recent_split.id),
        )
        old_rows = []
        for kind in ("tool", "text", "usage", "try"):
            old_rows.append((_now(), "p", old_split.id, None, kind, "{}"))
        old_rows.append((_now(), "p", old_split.id, None, "created", "{}"))
        old_rows.append((_now(), "p", old_split.id, None, "split", "{}"))
        old_rows.append((_now(), "p", recent_split.id, None, "tool", "{}"))
        conn.executemany(
            "INSERT INTO events(at, project_id, ticket_id, run_id, kind, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            old_rows,
        )
    sessions = state / "sessions"
    sessions.mkdir(mode=0o700)
    handovers = state / "handovers"
    handovers.mkdir(mode=0o700)
    (sessions / f"{old_split.id}-g3-split-plan-0-0.json").write_text("{}")
    (handovers / f"{old_split.id}-g3-split-plan-0-0.json").write_text("{}")
    (sessions / f"{recent_split.id}-g0-split-plan-0-0.json").write_text("{}")
    _make_checkpoints(state, {
        f"{old_split.id}:3": 1,
        f"{recent_split.id}:0": 1,
    })

    result = retention.retain(state, 30)
    assert result.events_deleted == 4
    assert result.session_files_deleted == 1
    assert result.handover_files_deleted == 1
    assert result.checkpoint_threads_deleted == 1
    remaining = [(event.ticket_id, event.kind) for event in queue.read_events(0, 1000)]
    assert (old_split.id, "tool") not in remaining
    assert (old_split.id, "split") in remaining
    assert (recent_split.id, "tool") in remaining
    assert not (sessions / f"{old_split.id}-g3-split-plan-0-0.json").exists()
    assert not (handovers / f"{old_split.id}-g3-split-plan-0-0.json").exists()
    assert (sessions / f"{recent_split.id}-g0-split-plan-0-0.json").exists()
    assert _checkpoint_threads(state) == {f"{recent_split.id}:0"}
