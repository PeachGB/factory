from __future__ import annotations

import multiprocessing as mp
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from factory_graph.queue import (
    ConflictError,
    StateError,
    TicketQueue,
)


def _claim_for_process(state_dir: str, ticket_id: str, ready) -> None:
    queue = TicketQueue(state_dir, 5, 1)
    claim = queue.claim(ticket_id)
    ready.put(claim.id if claim is not None else None)
    time.sleep(120)


def _race_project(
    state_dir: str,
    ticket_id: str,
    project_id: str,
    start,
    release,
    results,
) -> None:
    queue = TicketQueue(state_dir, 5, 1)
    start.wait(30)
    try:
        with queue.project_lock(project_id):
            claim = queue.claim(ticket_id)
            if claim is None:
                results.put(None)
                release.wait(30)
                return
            results.put(claim.id)
            release.wait(30)
            try:
                claim.release("race finished")
            except Exception:
                pass
    except BlockingIOError:
        results.put(None)


def _kill_process(process) -> None:
    process.kill()
    process.join(15)
    assert process.exitcode is not None


def test_add_v1_fields_defaults_and_client_key(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    plain = queue.add("plain")
    assert plain.project_id is None
    assert plain.kind == "work"
    assert plain.template == "free"
    assert plain.fields == {}
    assert plain.assumptions == []
    assert plain.start == "auto"
    assert plain.pipeline_hash is None
    assert plain.stage is None
    assert plain.client_key is None

    full = queue.add(
        "full", details="d", repo="/repo", priority="high", checks=["make test"],
        project_id="p1", kind="research", template="research",
        fields={"question": "why"}, assumptions=["assume a"], start="now",
        client_key="client-1",
    )
    assert full.project_id == "p1"
    assert full.kind == "research"
    assert full.template == "research"
    assert full.fields == {"question": "why"}
    assert full.assumptions == ["assume a"]
    assert full.start == "now"
    assert full.client_key == "client-1"
    assert full.checks == ["make test"]

    again = queue.add(
        "changed", project_id="p2", client_key="client-1", priority="low",
    )
    assert again.id == full.id
    assert again.title == "full"
    assert again.project_id == "p1"
    assert len(queue.list()) == 2

    first = queue.add("no key one")
    second = queue.add("no key two")
    assert first.client_key is None and second.client_key is None
    assert first.id != second.id
    assert queue.add("other key", client_key="client-2").id != full.id

    with pytest.raises(ValueError):
        queue.add("bad priority", priority="urgent")
    with pytest.raises(ValueError):
        queue.add("bad kind", kind="other")
    with pytest.raises(ValueError):
        queue.add("bad template", template="other")
    with pytest.raises(ValueError):
        queue.add("bad start", start="later")


def test_claim_by_id_and_hold_rules(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    held = queue.add("held", project_id="p1", start="hold")
    ready = queue.add("ready", project_id="p1")
    high = queue.add("high", priority="high")
    low = queue.add("low", priority="low")

    claim = queue.claim(low.id)
    assert claim is not None
    assert claim.ticket.id == low.id
    with claim:
        claim.cancelled()
    assert queue.get(high.id).state == "queued"
    assert queue.get(low.id).state == "cancelled"

    # No id skips hold tickets and project tickets; with an id it claims that ticket even if held.
    with queue.claim() as claim:
        assert claim.ticket.id == high.id
        claim.cancelled()
    assert queue.claim() is None
    with queue.claim(ready.id) as claim:
        assert claim.ticket.id == ready.id
        claim.cancelled()
    with queue.claim(held.id) as claim:
        assert claim.ticket.id == held.id
        claim.cancelled()
    assert queue.claim("t-missing") is None

    future = queue.add("future", start="now")
    ctx = mp.get_context("spawn")
    ready_q = ctx.Queue()
    process = ctx.Process(
        target=_claim_for_process,
        args=(str(state), future.id, ready_q),
    )
    process.start()
    try:
        assert ready_q.get(timeout=30) == future.id
        requested = queue.interrupt(future.id)
        assert requested.state == "running"
        assert requested.start == "hold"
        assert queue.claim() is None
        assert queue.claim(future.id) is None  # live worker still holds the lock
    finally:
        _kill_process(process)
    assert queue.get(future.id).state == "running"
    assert queue.claim() is None
    with queue.claim(future.id) as claim:
        assert claim.ticket.id == future.id
        assert claim.ticket.start == "hold"
        assert claim.ticket.crashes == 1
        claim.release("secured")
    after = queue.get(future.id)
    assert after is not None
    assert after.state == "queued"
    assert after.start == "hold"
    assert queue.claim() is None
    with queue.claim(future.id) as claim:
        assert claim.ticket.id == future.id
        claim.cancelled()


def test_start_hold_interrupt_and_terminal_start_reset(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("start me")
    assert queue.start(ticket.id).start == "now"
    assert queue.interrupt(ticket.id).start == "hold"
    assert queue.hold(ticket.id).start == "hold"
    assert queue.start(ticket.id).start == "now"

    for outcome in ("done", "failed", "cancelled"):
        item = queue.add(f"reset {outcome}", start="now")
        with queue.claim(item.id) as claim:
            if outcome == "done":
                claim.done({})
            elif outcome == "failed":
                claim.failed("x")
            else:
                claim.cancelled()
        after = queue.get(item.id)
        assert after is not None
        assert after.start == "auto"

    waiting = queue.add("waiting", start="now")
    with queue.claim(waiting.id) as claim:
        claim.needs_you({"interrupt_id": "i-1", "kind": "ask"})
    assert queue.get(waiting.id).start == "now"
    answered = queue.answer(waiting.id, "ok")
    assert answered.state == "queued"
    assert answered.start == "now"

    released = queue.add("released", start="now")
    with queue.claim(released.id) as claim:
        claim.release("providers down", delay_s=0, waited=True)
    assert queue.get(released.id).start == "now"

    failed = queue.add("retry", start="now")
    with queue.claim(failed.id) as claim:
        claim.failed("broken")
    retried = queue.retry(failed.id)
    assert retried.state == "queued"
    assert retried.start == "now"
    assert retried.retry_requested is True

    queued_cancel = queue.add("cancel queued", start="now")
    cancelled = queue.cancel(queued_cancel.id)
    assert cancelled.state == "cancelled"
    assert cancelled.start == "auto"

    running_cancel = queue.add("cancel running", start="now")
    claim = queue.claim(running_cancel.id)
    assert claim is not None
    with claim:
        requested = queue.cancel(running_cancel.id)
        assert requested.state == "running"
        assert requested.start == "now"
        claim.cancelled()
    assert queue.get(running_cancel.id).start == "auto"

    with pytest.raises(StateError):
        queue.start(queued_cancel.id)
    with pytest.raises(StateError):
        queue.interrupt(queued_cancel.id)
    with pytest.raises(StateError):
        queue.start("t-missing")
    with pytest.raises(StateError):
        queue.interrupt("t-missing")


def test_stage_pipeline_hash_and_update_untouched_queued(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("editable", fields={"a": 1}, assumptions=["old"])
    updated = queue.update(
        ticket.id, title="edited", fields={"a": 2}, assumptions=["new"],
    )
    assert updated.title == "edited"
    assert updated.fields == {"a": 2}
    assert updated.assumptions == ["new"]
    only_title = queue.update(ticket.id, title="again")
    assert only_title.title == "again"
    assert only_title.fields == {"a": 2}

    assert queue.set_stage(ticket.id, "build").stage == "build"
    assert queue.set_stage(ticket.id, None).stage is None
    assert queue.set_pipeline_hash(ticket.id, "a" * 64).pipeline_hash == "a" * 64
    assert queue.set_pipeline_hash(ticket.id, None).pipeline_hash is None
    with pytest.raises(StateError):
        queue.set_stage("t-missing", "build")
    with pytest.raises(StateError):
        queue.set_pipeline_hash("t-missing", "a" * 64)

    claim = queue.claim(ticket.id)
    assert claim is not None
    with claim:
        with pytest.raises(StateError):
            queue.update(ticket.id, title="too late")
        claim.release("later")
    assert queue.get(ticket.id).attempts == 1
    with pytest.raises(StateError):
        queue.update(ticket.id, title="after attempt")
    with pytest.raises(StateError):
        queue.update("t-missing", title="missing")


def test_answer_decision_and_other_question_conflict(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("approval", project_id="p1")
    question = {
        "interrupt_id": "i-approve", "kind": "approval",
        "question": "Approve tree?", "context": {"tree": "abc"},
    }
    with queue.claim(ticket.id) as claim:
        claim.needs_you(question)
    with pytest.raises(ConflictError) as excinfo:
        queue.answer(ticket.id, "yes", interrupt_id="i-stale")
    assert "another question is pending" in str(excinfo.value)
    assert isinstance(excinfo.value, StateError)
    assert queue.get(ticket.id).state == "needs_you"

    with pytest.raises(ValueError):
        queue.answer(ticket.id, "yes", decision="maybe")
    answered = queue.answer(
        ticket.id, "looks good", interrupt_id="i-approve", decision="approve",
    )
    assert answered.state == "queued"
    assert answered.answer == {
        "interrupt_id": "i-approve", "text": "looks good",
        "decision": "approve",
    }
    answered_event = queue.events(ticket.id)[-1]
    assert answered_event.kind == "answered"
    assert answered_event.data == {
        "interrupt_id": "i-approve", "decision": "approve",
    }
    assert answered_event.project_id == "p1"

    rejected = queue.add("reject me")
    with queue.claim(rejected.id) as claim:
        claim.needs_you({
            "interrupt_id": "i-r", "kind": "approval",
            "question": "Approve?", "context": {},
        })
    after = queue.answer(rejected.id, "needs work", decision="reject")
    assert after.answer == {
        "interrupt_id": "i-r", "text": "needs work", "decision": "reject",
    }


def test_list_filters_limit_before_and_counts(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    high = queue.add("high", project_id="p1", priority="high", start="now")
    normal = queue.add("normal", project_id="p1")
    low = queue.add("low", project_id="p1", priority="low", start="hold")
    failed = queue.add("failed", project_id="p1", priority="normal")
    with queue.claim(failed.id) as claim:
        claim.failed("broken")
    waiting = queue.add("waiting", project_id="p1")
    with queue.claim(waiting.id) as claim:
        claim.needs_you({"interrupt_id": None, "kind": "ask"})
    done = queue.add("done", project_id="p1")
    with queue.claim(done.id) as claim:
        claim.done({})
    other = queue.add("other", project_id="p2")
    loose = queue.add("loose")

    assert [ticket.id for ticket in queue.list("queued")] == [
        high.id, normal.id, other.id, loose.id, low.id,
    ]
    p1 = queue.list(project_id="p1")
    assert [ticket.id for ticket in p1] == [
        high.id, normal.id, failed.id, waiting.id, done.id, low.id,
    ]
    filtered = queue.list(
        project_id="p1", states=["queued", "failed"],
    )
    assert [ticket.id for ticket in filtered] == [
        high.id, normal.id, failed.id, low.id,
    ]
    assert queue.list(project_id="p1", limit=2) == p1[:2]
    assert queue.list(project_id="p1", before=p1[2].id) == p1[:2]
    assert queue.list(project_id="p1", limit=2, before=p1[4].id) == p1[2:4]
    assert queue.list(project_id="p1", limit=2, before=p1[2].id) == p1[:2]
    assert queue.list(project_id="p1", limit=1, before=p1[3].id) == p1[2:3]
    assert queue.list(project_id="p1", before=p1[0].id) == []
    assert queue.list(before="t-missing") == []
    assert queue.list(limit=0) == []
    assert queue.list(states=[]) == []
    with pytest.raises(ValueError):
        queue.list(state="nope")
    with pytest.raises(ValueError):
        queue.list(state="queued", states=["queued"])
    with pytest.raises(ValueError):
        queue.list(limit=-1)
    with pytest.raises(ValueError):
        queue.list(states=["queued", "nope"])

    # queued p1: high, normal, low; failed: failed; needs_you: waiting; done ignored.
    assert queue.counts("p1") == {
        "queued": 3, "running": 0, "needs_you": 1, "failed": 1,
    }
    assert queue.counts("p2") == {
        "queued": 1, "running": 0, "needs_you": 0, "failed": 0,
    }
    assert queue.counts("missing") == {
        "queued": 0, "running": 0, "needs_you": 0, "failed": 0,
    }
    assert queue.counts() == {
        "p1": {"queued": 3, "running": 0, "needs_you": 1, "failed": 1},
        "p2": {"queued": 1, "running": 0, "needs_you": 0, "failed": 0},
    }


def test_next_for_follows_the_scheduler_query(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    high_auto = queue.add("high auto", project_id="p1", priority="high")
    low_now = queue.add(
        "low now", project_id="p1", priority="low", start="now",
    )
    held = queue.add(
        "held high", project_id="p1", priority="high", start="hold",
    )
    queue.add("other project", project_id="p2")

    assert queue.next_for("p1", "manual", now) == low_now.id
    assert queue.next_for("p1", "auto", now) == high_auto.id
    assert queue.next_for("p2", "auto", now) == queue.list(project_id="p2")[0].id

    queue.cancel(high_auto.id)
    assert queue.next_for("p1", "auto", now) == low_now.id
    assert queue.next_for("p1", "manual", now) == low_now.id
    queue.cancel(low_now.id)
    assert queue.next_for("p1", "auto", now) is None
    assert queue.next_for("missing", "auto", now) is None
    with pytest.raises(ValueError):
        queue.next_for("p1", "weird", now)

    running = queue.add("running", project_id="p1", priority="low")
    claim = queue.claim(running.id)
    assert claim is not None
    try:
        assert queue.next_for("p1", "manual", now) == running.id
    finally:
        claim.release("done with query")
        assert queue.get(running.id).state == "queued"
    queue.interrupt(running.id)
    assert queue.next_for("p1", "auto", now) is None

    delayed = queue.add("delayed", project_id="p3")
    claim = queue.claim(delayed.id)
    assert claim is not None
    with claim:
        claim.release("wait", delay_s=3600, waited=True)
    assert queue.next_for("p3", "auto", now) is None
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(
        timespec="microseconds",
    )
    assert queue.next_for("p3", "auto", later) == delayed.id
    assert queue.get(held.id).state == "queued"


def test_changes_add_apply_pending_and_events(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("parent", project_id="p1")
    first = queue.add_change(ticket.id, "first change")
    assert first.ticket_id == ticket.id
    assert first.text == "first change"
    assert first.state == "pending"
    assert first.effect is None
    assert first.new_ticket_id is None
    assert first.applied_at is None
    second = queue.add_change(ticket.id, "second change")
    assert [change.id for change in queue.pending_changes(ticket.id)] == [
        first.id, second.id,
    ]
    assert [change.id for change in queue.changes(ticket.id)] == [
        first.id, second.id,
    ]
    created_event = queue.events(ticket.id)[-1]
    assert created_event.kind == "change"
    assert created_event.project_id == "p1"
    assert created_event.data == {"id": second.id, "state": "pending"}

    applied = queue.mark_applied([first.id], "added")
    assert len(applied) == 1
    assert applied[0].state == "applied"
    assert applied[0].effect == "added"
    assert applied[0].applied_at is not None
    assert [change.id for change in queue.pending_changes(ticket.id)] == [
        second.id,
    ]
    event_count = len(queue.events(ticket.id))
    assert queue.mark_applied([first.id], "added") == []
    assert len(queue.events(ticket.id)) == event_count
    assert queue.mark_applied([], "added") == []
    reopened = queue.mark_applied([second.id], "reopened")
    assert reopened[0].effect == "reopened"
    assert reopened[0].state == "applied"
    with pytest.raises(ValueError):
        queue.mark_applied([second.id], "other")
    with pytest.raises(StateError):
        queue.add_change("t-missing", "none")

    running = queue.add("running change", start="auto", project_id="p1")
    with queue.claim(running.id) as claim:
        change = queue.add_change(running.id, "apply now", now=True)
        assert queue.get(running.id).start == "now"
        assert queue.get(running.id).state == "running"
        assert change.state == "pending"
        claim.release("interrupted")
    assert queue.get(running.id).start == "now"


def test_add_change_ticket_spin_off_and_followup_limit(tmp_path: Path) -> None:
    queue = TicketQueue(
        tmp_path / "state", followups_per_ticket=1, followup_depth=1,
    )
    parent = queue.add(
        "parent", repo="/repo", priority="high", project_id="p1",
        start="now", checks=["make test"],
    )
    change = queue.add_change(parent.id, "spin off this")
    child_id = queue.add_change_ticket(parent.id, change.id, "spin off this")
    child = queue.get(child_id)
    assert child is not None
    assert child.title == "spin off this"
    assert child.details == "spin off this"
    assert child.parent_id == parent.id
    assert child.depth == 1
    assert child.dedupe_key == f"change:{change.id}"
    assert child.project_id == "p1"
    assert child.priority == "high"
    assert child.repo == "/repo"
    assert child.checks == ["make test"]
    assert child.start == "now"
    assert child.state == "queued"
    assert queue.pending_changes(parent.id) == []
    moved = queue.changes(parent.id)[0]
    assert moved.state == "moved"
    assert moved.effect == "new_ticket"
    assert moved.new_ticket_id == child_id
    assert moved.applied_at is not None
    assert queue.add_change_ticket(parent.id, change.id, "ignored") == child_id
    assert len(queue.list()) == 2

    parent_events = queue.events(parent.id)
    moved_event = [e for e in parent_events if e.kind == "change"][-1]
    assert moved_event.project_id == "p1"
    assert moved_event.data == {
        "id": change.id, "state": "moved", "effect": "new_ticket",
        "new_ticket_id": child_id,
    }
    child_events = queue.events(child_id)
    assert child_events[0].kind == "created"
    assert child_events[0].project_id == "p1"

    # Change tickets share parent_id but do not count towards followups_per_ticket.
    follow_id = queue.add_followup(parent.id, "fu-1", "follow up")
    assert queue.get(follow_id).project_id == "p1"
    with pytest.raises(ValueError):
        queue.add_followup(parent.id, "fu-2", "too many")

    auto_parent = queue.add("auto parent", project_id="p1")
    auto_change = queue.add_change(auto_parent.id, "auto spin")
    auto_child = queue.get(
        queue.add_change_ticket(auto_parent.id, auto_change.id, "auto spin"),
    )
    assert auto_child is not None
    assert auto_child.start == "auto"
    with pytest.raises(ValueError):
        queue.add_change_ticket("t-missing", change.id, "x")
    with pytest.raises(ValueError):
        queue.add_change_ticket(parent.id, 999999, "x")


def test_project_state_pause_resume_and_adopt(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    assert queue.project_state("p1").paused is False
    assert queue.project_state("p1").pause_reason is None
    paused = queue.pause("p1", "workers crashed")
    assert paused.paused is True
    assert paused.pause_reason == "workers crashed"
    assert queue.project_state("p1") == paused
    pause_event = queue.read_events(kinds=["project"])[-1]
    assert pause_event.kind == "project"
    assert pause_event.project_id == "p1"
    assert pause_event.data == {"id": "p1", "action": "pause"}

    other_process = TicketQueue(state)
    assert other_process.project_state("p1").paused is True
    resumed = other_process.resume("p1")
    assert resumed.paused is False
    assert resumed.pause_reason is None
    assert queue.project_state("p1").paused is False

    first = queue.add("first", repo="/repo/one")
    second = queue.add("second", repo="/repo/one")
    assigned = queue.add("assigned", repo="/repo/one", project_id="p2")
    other = queue.add("other repo", repo="/repo/two")
    assert queue.adopt("/repo/one", "p1") == [first.id, second.id]
    assert queue.get(first.id).project_id == "p1"
    assert queue.get(second.id).project_id == "p1"
    assert queue.get(assigned.id).project_id == "p2"
    assert queue.get(other.id).project_id is None
    assert queue.adopt("/repo/one", "p1") == []
    assert queue.adopt(Path("/repo/one"), "p3") == []


def test_events_fill_project_id_and_read_events_filters(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("events", project_id="p1")
    with queue.claim(ticket.id) as claim:
        claim.done({"ok": True})
    own = queue.events(ticket.id)
    assert [event.kind for event in own] == ["created", "claimed", "done"]
    assert all(event.project_id == "p1" for event in own)
    assert [event.seq for event in own] == sorted(event.seq for event in own)
    assert all(event.ticket_id == ticket.id for event in own)
    assert all(event.run_id is None for event in own)

    queue.add_event(ticket.id, "note", {"value": 1})
    assert queue.events(ticket.id)[-1].project_id == "p1"
    custom_seq = queue.event(
        "custom", {"x": 1}, ticket_id=ticket.id, run_id=7,
    )
    loose_seq = queue.event("loose", {"y": 2}, project_id="p1", run_id=9)
    project_seq = queue.event(
        "project", {"id": "p2", "action": "pause"}, project_id="p2",
    )
    assert queue.last_seq() == project_seq > loose_seq > custom_seq

    all_events = queue.read_events(0, 100)
    assert [event.seq for event in all_events] == sorted(
        event.seq for event in all_events
    )
    assert queue.read_events(
        after=own[0].seq, limit=100, ticket_id=ticket.id,
    ) == [event for event in queue.read_events(0, 100) if event.seq > own[0].seq and event.ticket_id == ticket.id]
    assert {event.kind for event in queue.read_events(
        0, 100, kinds=["created", "custom"],
    )} == {"created", "custom"}
    assert [event.seq for event in queue.read_events(
        0, 100, run_id=7,
    )] == [custom_seq]
    assert [event.seq for event in queue.read_events(
        0, 100, project_id="p2",
    )] == [project_seq]
    assert queue.read_events(0, 2, latest=False) == all_events[:2]
    assert queue.read_events(0, 2, latest=True) == all_events[-2:]
    assert queue.read_events(0, 100, before=custom_seq) == [
        event for event in all_events if event.seq < custom_seq
    ]
    assert queue.read_events(project_seq, 100) == []
    assert queue.read_events(0, 100, kinds=[]) == []
    assert queue.read_events(0, 0) == []
    assert queue.read_events(after=loose_seq, limit=100, before=custom_seq) == []

    # The cursor never moves backwards when retention deletes every event.
    import sqlite3
    with sqlite3.connect(tmp_path / "state" / "queue.db") as conn:
        conn.execute("DELETE FROM events")
    assert queue.last_seq() == project_seq
    assert queue.read_events(0, 100) == []


def test_list_before_returns_the_adjacent_previous_page(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    for index in range(5):
        queue.add(str(index))
    order = queue.list()
    assert len(order) == 5
    previous = queue.list(limit=2, before=order[4].id)
    assert [ticket.id for ticket in previous] == [ticket.id for ticket in order[2:4]]
    earlier = queue.list(limit=2, before=previous[0].id)
    assert [ticket.id for ticket in earlier] == [ticket.id for ticket in order[:2]]
    assert queue.list(limit=2, before=earlier[0].id) == []


def test_crash_limit_marks_the_failed_ticket_runs_interrupted(tmp_path: Path) -> None:
    import sqlite3

    from factory_graph import runlog

    queue = TicketQueue(tmp_path / "state", crash_claims=1)
    ticket = queue.add("crashed")
    claim = queue.claim()
    assert claim is not None
    os.close(claim._lock_fd)
    recorder = runlog.Recorder(queue.db_path)
    recorder.run_started(
        key="t-crashed-run", ticket_id=ticket.id, generation=0, node="plan",
        agent=None, role=None, round=0, tree=None,
    )
    recorder.close()
    assert queue.claim() is None
    assert queue.get(ticket.id).state == "failed"
    with sqlite3.connect(queue.db_path) as conn:
        rows = conn.execute(
            "SELECT state, ended_at FROM runs WHERE ticket_id = ?", (ticket.id,),
        ).fetchall()
    assert [row[0] for row in rows] == ["interrupted"]
    assert rows[0][1] is not None


def test_merge_row_helpers(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    merge_ticket = queue.add("merge", kind="merge", project_id="p1")
    target_sha = "a" * 40
    integration_sha = "b" * 40
    merge = queue.add_merge(
        merge_ticket.id, "p1", "main", target_sha, integration_sha,
    )
    assert merge.ticket_id == merge_ticket.id
    assert merge.project_id == "p1"
    assert merge.target_branch == "main"
    assert merge.target_sha == target_sha
    assert merge.integration_sha == integration_sha
    assert merge.merge_sha is None
    assert merge.state == "preparing"
    assert queue.get_merge(merge_ticket.id) == merge
    assert queue.merges("p1") == [merge]
    assert queue.merges() == [merge]

    ready_sha = "c" * 40
    ready = queue.update_merge(
        merge_ticket.id, state="ready", merge_sha=ready_sha,
    )
    assert ready.state == "ready"
    assert ready.merge_sha == ready_sha
    assert ready.updated_at >= merge.updated_at
    assert queue.get_merge(merge_ticket.id).state == "ready"
    with pytest.raises(ValueError):
        queue.update_merge(merge_ticket.id, state="other")
    with pytest.raises(ValueError):
        queue.update_merge(merge_ticket.id, nope="x")
    with pytest.raises(StateError):
        queue.update_merge("t-missing", state="ready")
    with pytest.raises(ValueError):
        queue.add_merge(
            "t-other", "p1", "main", target_sha, integration_sha, state="bad",
        )
    assert queue.get_merge("t-missing") is None


def test_project_lock_is_non_blocking_and_private(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    lock_path = state / "locks" / "project-p1.lock"
    with queue.project_lock("p1"):
        assert lock_path.exists()
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
        with pytest.raises(BlockingIOError):
            with queue.project_lock("p1"):
                pass
    with queue.project_lock("p1"):
        pass
    assert lock_path.exists()


def test_two_processes_cannot_claim_two_tickets_of_one_project(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    first = queue.add("first", project_id="p1")
    second = queue.add("second", project_id="p1")
    ctx = mp.get_context("spawn")
    start = ctx.Event()
    release = ctx.Event()
    results = ctx.Queue()
    processes = [
        ctx.Process(
            target=_race_project,
            args=(str(state), ticket.id, "p1", start, release, results),
        )
        for ticket in (first, second)
    ]
    for process in processes:
        process.start()
    try:
        start.set()
        outcomes = [results.get(timeout=30), results.get(timeout=30)]
    finally:
        release.set()
        for process in processes:
            process.join(30)
            assert process.exitcode == 0
    assert outcomes.count(None) == 1
    claimed_id = next(item for item in outcomes if item is not None)
    assert claimed_id in (first.id, second.id)
    unclaimed_id = second.id if claimed_id == first.id else first.id
    assert queue.get(claimed_id).state == "queued"
    assert queue.get(unclaimed_id).state == "queued"
    with queue.project_lock("p1"):
        with queue.claim(unclaimed_id) as claim:
            assert claim.ticket.id == unclaimed_id
            claim.cancelled()
