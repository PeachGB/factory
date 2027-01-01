from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory_graph.notify import NoticePump
from factory_graph.queue import TicketQueue
from factory_graph.scheduler import ProjectView, Scheduler
from factory_graph.service import QueueEventSource

STUB = r'''
import json, os, signal, sys, time
from pathlib import Path
from factory_graph.queue import TicketQueue

ticket_id = sys.argv[1] if len(sys.argv) > 1 else ""
mode_file = os.environ.get("STUB_MODE_FILE")
if mode_file and Path(mode_file).exists():
    mode = Path(mode_file).read_text().strip()
else:
    mode = os.environ.get("STUB_MODE", "done")
marker = os.environ.get("STUB_MARKER")

def record(event, **extra):
    if not marker:
        return
    item = {"event": event, "id": ticket_id, "pid": os.getpid(), "t": time.time()}
    item.update(extra)
    with open(marker, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(item) + "\n")

record("spawn", mode=mode)
if mode == "fail":
    os._exit(1)
if mode == "exit3":
    os._exit(3)

claim = None
def on_term(signum, frame):
    record("term")
    if claim is not None:
        try:
            claim.release("terminated")
        except Exception as exc:
            record("release_error", error=repr(exc))
    raise SystemExit(0)

signal.signal(signal.SIGTERM, on_term)
if mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

if ticket_id.startswith("j-"):
    record("job_started")
    if mode == "job_child":
        import subprocess
        # The child announces itself only after its PDEATHSIG is armed, so the
        # test never cancels inside the fork-to-prctl window.
        child = subprocess.Popen([
            sys.executable, "-c",
            "import ctypes, os, signal, time; "
            "ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0); "
            "open(os.environ['STUB_MARKER'] + '.child-ready', 'a').close(); "
            "time.sleep(120)",
        ])
        record("child", child_pid=child.pid)
        while True:
            time.sleep(0.2)
    if mode in ("sleep", "ignore_term"):
        while True:
            time.sleep(0.2)
    time.sleep(float(os.environ.get("STUB_SLEEP", "0.05")))
    record("job_exit")
    os._exit(0)

state_dir = os.environ["STUB_STATE_DIR"]
queue = TicketQueue(state_dir)
ticket = queue.get(ticket_id)
if ticket is None:
    os._exit(3)
project_id = ticket.project_id or "p"
try:
    with queue.project_lock(project_id):
        claim = queue.claim(ticket_id)
        if claim is None:
            record("nothing")
            os._exit(3)
        with claim:
            record("claimed", project_id=project_id, attempt=claim.ticket.attempts,
                   state=claim.ticket.state)
            if mode in ("sleep", "ignore_term"):
                while True:
                    time.sleep(0.2)
            if mode == "slowdone":
                time.sleep(float(os.environ.get("STUB_SLEEP", "0.4")))
            claim.done({})
            record("done", project_id=project_id)
except BlockingIOError:
    record("locked")
    os._exit(3)
'''


def _stub(tmp_path: Path) -> Path:
    path = tmp_path / "stub_worker.py"
    path.write_text(STUB, encoding="utf-8")
    return path


def _env(tmp_path: Path, queue: TicketQueue, mode: str = "done", **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "STUB_STATE_DIR": str(queue.state_dir),
        "STUB_MARKER": str(tmp_path / "marker.jsonl"),
        "STUB_MODE": mode,
    })
    env.update(extra)
    return env


def _records(tmp_path: Path, event: str | None = None) -> list[dict]:
    path = tmp_path / "marker.jsonl"
    if not path.exists():
        return []
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if event is None or item["event"] == event:
            items.append(item)
    return items


async def _wait(predicate, timeout: float = 6.0, message: str = "condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if loop.time() >= deadline:
            raise AssertionError(f"timed out waiting for {message}")
        await asyncio.sleep(0.02)


@asynccontextmanager
async def _running(scheduler: Scheduler):
    task = asyncio.create_task(scheduler.run())
    try:
        yield scheduler
    finally:
        try:
            scheduler.stop(grace_s=1.0)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def _fresh(tmp_path: Path, *, mode: str = "done", **extra: str):
    state = tmp_path / "state"
    queue = TicketQueue(state)
    stub = _stub(tmp_path)
    env = _env(tmp_path, queue, mode, **extra)
    return queue, stub, env


def test_two_projects_run_in_parallel_with_one_ticket_each(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="slowdone", STUB_SLEEP="0.45")
    first = queue.add("one", project_id="p1")
    second = queue.add("two", project_id="p2")
    projects = [
        ProjectView("p1", "auto", str(tmp_path), "Uno"),
        ProjectView("p2", "auto", str(tmp_path), "Dos"),
    ]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.03,
    )

    async def scenario():
        async with _running(scheduler):
            await _wait(lambda: len(scheduler.running()) == 2, message="two workers")
            running = scheduler.running()
            assert {item["project_id"] for item in running} == {"p1", "p2"}
            assert len({item["pid"] for item in running}) == 2
            for item in running:
                assert set(item) == {"ticket_id", "project_id", "pid", "started_at"}
            await _wait(
                lambda: queue.get(first.id).state == "done"
                and queue.get(second.id).state == "done",
                message="both tickets done",
            )
        claims = _records(tmp_path, "claimed")
        assert {item["id"] for item in claims} == {first.id, second.id}
        assert len({item["pid"] for item in claims}) == 2

    asyncio.run(scenario())


def test_projects_are_served_round_robin(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="slowdone", STUB_SLEEP="0.05")
    p1a = queue.add("p1a", project_id="p1")
    p1b = queue.add("p1b", project_id="p1")
    p2 = queue.add("p2", project_id="p2")
    projects = [
        ProjectView("p1", "auto", str(tmp_path), "Uno"),
        ProjectView("p2", "auto", str(tmp_path), "Dos"),
    ]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 1,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.03,
    )

    async def scenario():
        async with _running(scheduler):
            await _wait(
                lambda: all(queue.get(t.id).state == "done" for t in (p1a, p1b, p2)),
                message="all done",
            )

    asyncio.run(scenario())
    order = [item["id"] for item in _records(tmp_path, "claimed")]
    assert set(order[:2]) == {p1a.id, p2.id}
    assert order[2] == p1b.id


def test_paused_hold_and_manual_mode_start_nothing(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="done")
    ticket = queue.add("auto ticket", project_id="p1")
    projects = [ProjectView("p1", "manual", str(tmp_path), "Uno")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.03,
    )

    async def scenario():
        async with _running(scheduler):
            await asyncio.sleep(0.25)
            assert _records(tmp_path, "spawn") == []
            # Paused skips even an explicitly started (now) ticket.
            queue.pause("p1", "paused by user")
            queue.start(ticket.id)
            await asyncio.sleep(0.25)
            assert _records(tmp_path, "spawn") == []
            # Resuming runs the "now" ticket; an automatic one waits in manual mode.
            manual_auto = queue.add("manual auto", project_id="p1")
            queue.resume("p1")
            await _wait(lambda: queue.get(ticket.id).state == "done", message="now ticket")
            await asyncio.sleep(0.2)
            assert _records(tmp_path, "spawn")[0]["id"] == ticket.id
            assert len(_records(tmp_path, "spawn")) == 1
            assert queue.get(manual_auto.id).state == "queued"
            queue.start(manual_auto.id)
            await _wait(lambda: queue.get(manual_auto.id).state == "done", message="manual now")
        # A hold ticket is not picked in auto mode.
        os.unlink(tmp_path / "marker.jsonl")
        hold = queue.add("held", project_id="p1", start="hold")
        scheduler2 = Scheduler(
            queue, lambda: [ProjectView("p1", "auto", str(tmp_path), "Uno")],
            lambda: 1, lambda item_id: [sys.executable, str(stub), item_id],
            env=env, interval=0.03,
        )
        async with _running(scheduler2):
            await asyncio.sleep(0.25)
            assert _records(tmp_path, "spawn") == []
            assert queue.get(hold.id).state == "queued"
            queue.start(hold.id)
            await _wait(lambda: queue.get(hold.id).state == "done", message="hold start")

    asyncio.run(scenario())


def test_crash_loop_pauses_after_third_time_and_emits_notice(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="fail")
    ticket = queue.add("crashes", project_id="p1")
    projects = [ProjectView("p1", "auto", str(tmp_path), "Tienda web")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.02, backoff_delays=(0.05, 0.05, 0.05),
        nothing_delay=0.05,
    )

    async def scenario():
        loop = asyncio.get_running_loop()
        events = QueueEventSource(queue, poll_interval=0.03)
        events.attach(loop)
        config = SimpleNamespace(service=SimpleNamespace(notify=False))
        pump = NoticePump(
            queue, events,
            config_provider=lambda: config,
            project_name={"p1": "Tienda web"},
            start_cursor=queue.last_seq(),
        )
        pump_task = asyncio.create_task(pump.run())
        try:
            async with _running(scheduler):
                await _wait(
                    lambda: queue.project_state("p1").paused,
                    message="project pause",
                )
                state = queue.project_state("p1")
                assert state.pause_reason and "3" in state.pause_reason
                await _wait(
                    lambda: any(
                        event.kind == "notice"
                        and event.data.get("code") == "project_paused"
                        for event in queue.read_events(0, 1000)
                    ),
                    message="project_paused notice",
                )
            await asyncio.sleep(0.1)
        finally:
            pump._closed = True
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass
            await events.close()

    asyncio.run(scenario())
    assert len(_records(tmp_path, "spawn")) == 3
    notices = [
        event for event in queue.read_events(0, 1000)
        if event.kind == "notice" and event.data.get("code") == "project_paused"
    ]
    assert len(notices) == 1
    assert notices[0].data["level"] == "error"
    assert notices[0].data["params"]["project"] == "Tienda web"
    assert notices[0].project_id == "p1"
    assert queue.get(ticket.id).state == "queued"


def test_exit3_is_a_short_wait_without_backoff_or_pause(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="exit3")
    queue.add("never claims", project_id="p1")
    projects = [ProjectView("p1", "auto", str(tmp_path), "Uno")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.02, backoff_delays=(0.05, 0.05, 0.05),
        nothing_delay=0.05,
    )

    async def scenario():
        async with _running(scheduler):
            await _wait(
                lambda: len(_records(tmp_path, "spawn")) >= 5,
                timeout=4.0, message="several exit-3 spawns",
            )
            assert not queue.project_state("p1").paused
            assert queue.project_state("p1").pause_reason is None

    asyncio.run(scenario())
    assert not queue.project_state("p1").paused


def test_old_worker_holding_project_lock_does_not_spin(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="done")
    queue.add("waits", project_id="p1")
    projects = [ProjectView("p1", "auto", str(tmp_path), "Uno")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.02, nothing_delay=0.05,
    )

    with queue.project_lock("p1"):
        async def locked_scenario():
            async with _running(scheduler):
                await asyncio.sleep(0.25)
                assert _records(tmp_path, "spawn") == []
        asyncio.run(locked_scenario())
    # Once the old lock disappears the queued ticket is scheduled normally.
    scheduler2 = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.02,
    )

    async def after_scenario():
        async with _running(scheduler2):
            await _wait(
                lambda: queue.get(queue.list()[0].id).state == "done",
                message="ticket after lock free",
            )

    asyncio.run(after_scenario())


def test_kill_9_of_worker_is_reclaimed_and_finishes(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path)
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("sleep", encoding="utf-8")
    env["STUB_MODE_FILE"] = str(mode_file)
    ticket = queue.add("sleeps", project_id="p1")
    projects = [ProjectView("p1", "auto", str(tmp_path), "Uno")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.03,
    )

    async def scenario():
        async with _running(scheduler):
            claim = await _wait(
                lambda: (_records(tmp_path, "claimed") or [None])[0],
                message="first claim",
            )
            assert claim is not None
            pid = int(claim["pid"])
            assert queue.get(ticket.id).state == "running"
            mode_file.write_text("done", encoding="utf-8")
            os.kill(pid, signal.SIGKILL)
            await _wait(
                lambda: queue.get(ticket.id).state == "done",
                message="ticket done after reclaim",
            )

    asyncio.run(scenario())
    claims = _records(tmp_path, "claimed")
    assert len(claims) == 2
    assert claims[1]["pid"] != claims[0]["pid"]
    assert claims[1]["attempt"] == 2
    reclaimed = [
        event for event in queue.read_events(0, 1000) if event.kind == "claimed"
    ]
    assert len(reclaimed) == 2 and reclaimed[1].data["reclaimed"] is True


def test_interrupt_sends_sigterm_then_sigkill_after_grace(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="ignore_term")
    ticket = queue.add("stubborn", project_id="p1")
    projects = [ProjectView("p1", "auto", str(tmp_path), "Uno")]
    scheduler = Scheduler(
        queue, lambda: projects, lambda: 2,
        lambda item_id: [sys.executable, str(stub), item_id],
        env=env, interval=0.03, interrupt_grace_s=0.3,
    )

    async def scenario():
        async with _running(scheduler):
            claim = await _wait(
                lambda: (_records(tmp_path, "claimed") or [None])[0],
                message="claim",
            )
            pid = int(claim["pid"])
            assert scheduler.interrupt(ticket.id) is True
            assert scheduler.interrupt(ticket.id) is True
            await _wait(lambda: not _alive(pid), timeout=4.0, message="sigkill")
            assert scheduler.running() == []
            assert queue.get(ticket.id).state == "running"

    asyncio.run(scenario())


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _add_job(queue: TicketQueue, job_id: str, project_id: str = "p1", minute: int = 0) -> None:
    stamp = datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc).isoformat(
        timespec="microseconds",
    )
    with queue._connect(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs(id, kind, project_id, state, input_json, created_at) "
            "VALUES (?, 'chat', ?, 'queued', '{}', ?)",
            (job_id, project_id, stamp),
        )


def test_jobs_at_most_two_timeout_marks_failed(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="sleep")
    for index in range(3):
        _add_job(queue, f"j-0000000{index}", minute=index)
    scheduler = Scheduler(
        queue, lambda: [], lambda: 2, lambda item_id: [],
        job_argv=lambda job_id: [sys.executable, str(stub), job_id],
        env=env, interval=0.03, job_limit_s=0.35,
    )

    async def scenario():
        async with _running(scheduler):
            await _wait(
                lambda: len(scheduler.running_jobs()) == 2,
                message="two jobs running",
            )
            assert scheduler.job_count() == 2
            with queue._connect() as conn:
                running = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state = 'running'",
                ).fetchone()[0]
            assert running == 2
            await _wait(
                lambda: _job_state(queue, "j-00000000") == "failed",
                timeout=4.0, message="job timeout",
            )
            with queue._connect() as conn:
                row = conn.execute(
                    "SELECT state, error FROM jobs WHERE id = 'j-00000000'",
                ).fetchone()
                assert row["state"] == "failed" and "timed out" in row["error"]
                running_now = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state = 'running'",
                ).fetchone()[0]
                assert running_now <= 2

    asyncio.run(scenario())


def _job_state(queue: TicketQueue, job_id: str) -> str | None:
    with queue._connect() as conn:
        row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else str(row["state"])


def test_cancel_job_running_and_queued(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="sleep")
    _add_job(queue, "j-abcdef01")
    _add_job(queue, "j-abcdef02", minute=1)
    scheduler = Scheduler(
        queue, lambda: [], lambda: 2, lambda item_id: [],
        job_argv=lambda job_id: [sys.executable, str(stub), job_id],
        env=env, interval=0.03, job_limit_s=60.0, max_jobs=1,
    )

    async def scenario():
        async with _running(scheduler):
            await _wait(
                lambda: len(scheduler.running_jobs()) == 1,
                message="job running",
            )
            assert scheduler.cancel_job("j-abcdef01") is True
            assert _job_state(queue, "j-abcdef01") == "cancelled"
            assert scheduler.cancel_job("j-abcdef01") is False
            assert scheduler.cancel_job("j-abcdef02") is True
            assert _job_state(queue, "j-abcdef02") == "cancelled"
            await _wait(
                lambda: scheduler.running_jobs() == [],
                message="cancelled job exited",
            )
            assert scheduler.cancel_job("j-missing00") is False

    asyncio.run(scenario())


def test_cancel_job_kills_the_child_model_process(tmp_path: Path) -> None:
    queue, stub, env = _fresh(tmp_path, mode="job_child")
    _add_job(queue, "j-abcdef03")
    scheduler = Scheduler(
        queue, lambda: [], lambda: 2, lambda item_id: [],
        job_argv=lambda job_id: [sys.executable, str(stub), job_id],
        env=env, interval=0.03, job_limit_s=60.0, max_jobs=1,
    )

    async def scenario():
        async with _running(scheduler):
            def child_ready() -> bool:
                return (
                    len(_records(tmp_path, "child")) == 1
                    and (tmp_path / "marker.jsonl.child-ready").exists()
                )
            await _wait(
                child_ready,
                message="test job child started",
            )
            child_pid = _records(tmp_path, "child")[0]["child_pid"]
            assert _alive(child_pid)
            assert scheduler.cancel_job("j-abcdef03") is True
            assert _job_state(queue, "j-abcdef03") == "cancelled"
            await _wait(lambda: scheduler.running_jobs() == [], message="job exited")
            await _wait(lambda: not _alive(child_pid), message="model child killed")

    asyncio.run(scenario())
