from __future__ import annotations

import multiprocessing as mp
import os
import re
import signal
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from factory_graph.queue import StateError, TicketQueue


def _race_claim(state_dir: str, start, release, results) -> None:
    queue = TicketQueue(state_dir, 5, 1)
    start.wait(30)
    claim = queue.claim()
    if claim is None:
        results.put(None)
        release.wait(30)
        return
    results.put(claim.ticket.id)
    release.wait(30)
    try:
        claim.release("race finished")
    except Exception:
        pass


def _claim_hold(state_dir: str, ready) -> None:
    queue = TicketQueue(state_dir, 5, 1)
    claim = queue.claim()
    ready.put(claim.ticket.id if claim is not None else None)
    time.sleep(120)


def _hold_until_stopped(state_dir: str, ready, stop) -> None:
    queue = TicketQueue(state_dir, 5, 1)
    claim = queue.claim()
    ready.put(claim.ticket.id if claim is not None else None)
    stop.wait(30)
    if claim is not None:
        try:
            claim.release("stopped")
        except Exception:
            pass


def _start_claim_process(ctx, state_dir: Path):
    ready = ctx.Queue()
    process = ctx.Process(target=_claim_hold, args=(str(state_dir), ready))
    process.start()
    ticket_id = ready.get(timeout=30)
    return process, ticket_id


def _kill_process(process) -> None:
    process.kill()
    process.join(15)
    if process.is_alive():
        process.terminate()
        process.join(5)
    assert process.exitcode is not None


def test_two_processes_racing_claim_only_one_wins(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("race")
    ctx = mp.get_context("spawn")
    start = ctx.Event()
    release = ctx.Event()
    results = ctx.Queue()
    processes = [
        ctx.Process(target=_race_claim, args=(str(state), start, release, results))
        for _ in range(2)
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
    assert sum(outcome is not None for outcome in outcomes) == 1
    assert outcomes.count(ticket.id) == 1


def test_sigkill_releases_claim_and_reclaims_with_attempts(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("crash me")
    ctx = mp.get_context("spawn")
    process, held_id = _start_claim_process(ctx, state)
    assert held_id == ticket.id
    _kill_process(process)
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == ticket.id
    assert claim.ticket.attempts == 2
    assert claim.ticket.crashes == 1
    claim.done({"ok": True})
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result == {"ok": True}
    assert after.crashes == 0


def test_live_process_claim_is_never_taken(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("live")
    ctx = mp.get_context("spawn")
    ready = ctx.Queue()
    stop = ctx.Event()
    process = ctx.Process(target=_hold_until_stopped, args=(str(state), ready, stop))
    process.start()
    try:
        assert ready.get(timeout=30) == ticket.id
        assert queue.claim() is None
    finally:
        stop.set()
        process.join(30)
    assert process.exitcode == 0
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == ticket.id
    claim.release("done with test")


def test_crash_limit_fails_on_crash_claims_th_death_and_continues(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state, crash_claims=2)
    first = queue.add("first")
    second = queue.add("second")
    ctx = mp.get_context("spawn")
    for expected in (first.id, first.id):
        process, held_id = _start_claim_process(ctx, state)
        assert held_id == expected
        _kill_process(process)
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == second.id
    failed = queue.get(first.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.crashes == 2
    assert failed.error is not None
    claim.done({})


def test_context_exit_without_outcome_or_with_exception_fails(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    no_outcome = queue.add("no outcome")
    with queue.claim() as claim:
        assert claim.ticket.id == no_outcome.id
    ticket = queue.get(no_outcome.id)
    assert ticket is not None
    assert ticket.state == "failed"
    assert ticket.error == "worker error"

    with_exception = queue.add("exception")
    with pytest.raises(RuntimeError):
        with queue.claim() as claim:
            assert claim.ticket.id == with_exception.id
            raise RuntimeError("boom")
    ticket = queue.get(with_exception.id)
    assert ticket is not None
    assert ticket.state == "failed"
    assert ticket.error == "worker error"


def test_done_after_context_closed_raises_and_done_is_not_overwritten(
    tmp_path: Path,
) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("finish")
    with queue.claim() as claim:
        claim.done({"value": 1})
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "done"
    assert after.result == {"value": 1}
    with pytest.raises(StateError):
        claim.done({"value": 2})
    with pytest.raises(StateError):
        claim.needs_you({})
    with pytest.raises(StateError):
        claim.new_generation()


def test_answer_only_from_needs_you_and_stores_interrupt_id(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("ask me")
    with pytest.raises(StateError):
        queue.answer(ticket.id, "too early")
    question = {
        "interrupt_id": "i-1",
        "kind": "ask",
        "question": "Which option?",
        "context": {"options": ["a", "b"]},
    }
    with queue.claim() as claim:
        claim.needs_you(question)
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert waiting.question == question
    answered = queue.answer(ticket.id, "option a")
    assert answered.state == "queued"
    assert answered.answer == {"interrupt_id": "i-1", "text": "option a"}
    with pytest.raises(StateError):
        queue.answer(ticket.id, "again")


def test_needs_you_accepts_none_interrupt_id(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("no interrupt")
    question = {
        "interrupt_id": None,
        "kind": "ask",
        "question": "Proceed?",
        "context": {},
    }
    with queue.claim() as claim:
        claim.needs_you(question)
    waiting = queue.get(ticket.id)
    assert waiting is not None
    assert waiting.state == "needs_you"
    assert waiting.question is not None
    assert waiting.question["interrupt_id"] is None
    answered = queue.answer(ticket.id, "yes")
    assert answered.answer == {"interrupt_id": None, "text": "yes"}
    assert answered.state == "queued"


def test_cancel_rules(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    queued = queue.add("queued")
    cancelled = queue.cancel(queued.id)
    assert cancelled.state == "cancelled"
    with pytest.raises(StateError):
        queue.cancel(queued.id)

    waiting = queue.add("waiting")
    with queue.claim() as claim:
        claim.needs_you({"interrupt_id": None, "kind": "ask"})
    assert queue.cancel(waiting.id).state == "cancelled"

    failed = queue.add("failed")
    with queue.claim() as claim:
        claim.failed("nope")
    assert queue.cancel(failed.id).state == "cancelled"

    running = queue.add("running")
    claim = queue.claim()
    assert claim.ticket.id == running.id
    requested = queue.cancel(running.id)
    assert requested.state == "running"
    assert requested.cancel_requested is True
    claim.cancelled()
    after = queue.get(running.id)
    assert after is not None
    assert after.state == "cancelled"

    done = queue.add("done")
    with queue.claim() as done_claim:
        done_claim.done({})
    with pytest.raises(StateError):
        queue.cancel(done.id)


def test_retry_rules(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    queued = queue.add("queued")
    with pytest.raises(StateError):
        queue.retry(queued.id)
    queue.cancel(queued.id)

    failed = queue.add("failed")
    with queue.claim() as claim:
        assert claim.ticket.id == failed.id
        claim.failed("broken")
    retried = queue.retry(failed.id)
    assert retried.state == "queued"
    assert retried.error is None
    assert retried.cancel_requested is False
    queue.cancel(failed.id)

    cancelled = queue.add("cancelled")
    queue.cancel(cancelled.id)
    assert queue.retry(cancelled.id).state == "queued"
    queue.cancel(cancelled.id)

    done = queue.add("done")
    with queue.claim() as claim:
        assert claim.ticket.id == done.id
        claim.done({})
    with pytest.raises(StateError):
        queue.retry(done.id)

    waiting = queue.add("waiting")
    with queue.claim() as claim:
        assert claim.ticket.id == waiting.id
        claim.needs_you({"interrupt_id": None, "kind": "ask"})
    with pytest.raises(StateError):
        queue.retry(waiting.id)


def test_priority_only_from_queued_and_changes_claim_order(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    low = queue.add("low", priority="low")
    normal = queue.add("normal", priority="normal")
    high = queue.add("high", priority="high")
    with pytest.raises(ValueError):
        queue.set_priority(normal.id, "urgent")
    updated = queue.set_priority(low.id, "high")
    assert updated.priority == "high"
    order = []
    for _ in range(3):
        with queue.claim() as claim:
            order.append(claim.ticket.title)
            claim.cancelled()
    assert order == ["low", "high", "normal"]

    failed = queue.add("failed")
    with queue.claim() as claim:
        claim.failed("x")
    with pytest.raises(StateError):
        queue.set_priority(failed.id, "high")

    done = queue.add("done")
    with queue.claim() as claim:
        claim.done({})
    with pytest.raises(StateError):
        queue.set_priority(done.id, "high")

    cancelled = queue.add("cancelled")
    queue.cancel(cancelled.id)
    with pytest.raises(StateError):
        queue.set_priority(cancelled.id, "high")

    waiting = queue.add("waiting")
    with queue.claim() as claim:
        claim.needs_you({"interrupt_id": None, "kind": "ask"})
    with pytest.raises(StateError):
        queue.set_priority(waiting.id, "high")

    running = queue.add("running")
    claim = queue.claim()
    assert claim.ticket.id == running.id
    with pytest.raises(StateError):
        queue.set_priority(running.id, "high")
    claim.failed("x")


def test_followups_idempotency_copy_fields_and_limits(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state", followups_per_ticket=2, followup_depth=1)
    parent = queue.add(
        "parent", details="parent details", repo="/tmp/repo", checks=["make test"],
        priority="high",
    )
    first_id = queue.add_followup(parent.id, "key-1", "first", "details 1")
    first = queue.get(first_id)
    assert first is not None
    assert re.fullmatch(r"t-[0-9a-f]{8}", first.id)
    assert first.parent_id == parent.id
    assert first.depth == 1
    assert first.priority == "low"
    assert first.repo == parent.repo
    assert first.checks == parent.checks
    assert first.title == "first"
    assert first.details == "details 1"
    again = queue.add_followup(parent.id, "key-1", "changed", "changed")
    assert again == first_id
    assert queue.get(first_id).title == "first"

    second_id = queue.add_followup(parent.id, "key-2", "second", "details 2")
    assert queue.add_followup(parent.id, "key-2", "ignored", "ignored") == second_id
    with pytest.raises(ValueError):
        queue.add_followup(parent.id, "key-3", "third", "details 3")
    with pytest.raises(ValueError):
        queue.add_followup(first_id, "nested", "nested", "depth limit")
    with pytest.raises(ValueError):
        queue.add_followup("t-00000000", "key", "missing parent", "")


def test_followup_depth_allows_configured_depth(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state", followups_per_ticket=5, followup_depth=2)
    parent = queue.add("root")
    child = queue.add_followup(parent.id, "one", "child", "")
    assert queue.get(child).depth == 1
    grandchild = queue.add_followup(child, "two", "grandchild", "")
    assert queue.get(grandchild).depth == 2
    with pytest.raises(ValueError):
        queue.add_followup(grandchild, "three", "great grandchild", "")


def test_followups_same_priority_keep_creation_order(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    parent = queue.add("root")
    ids = [
        queue.add_followup(parent.id, f"k{index}", f"follow {index}", "")
        for index in range(3)
    ]
    queue.cancel(parent.id)
    listed = [ticket.id for ticket in queue.list(state="queued")]
    assert listed == ids
    claimed = []
    for _ in range(3):
        with queue.claim() as claim:
            claimed.append(claim.ticket.id)
            claim.cancelled()
    assert claimed == ids


def test_release_waits_and_not_before(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    delayed = queue.add("delayed")
    next_ticket = queue.add("next")
    with queue.claim() as claim:
        assert claim.ticket.id == delayed.id
        claim.release("providers down", delay_s=3600, waited=True)
    waiting = queue.get(delayed.id)
    assert waiting is not None
    assert waiting.state == "queued"
    assert waiting.waits == 1
    assert waiting.not_before is not None
    with queue.claim() as claim:
        assert claim.ticket.id == next_ticket.id
        claim.done({})
    assert queue.claim() is None

    later = queue.add("later")
    with queue.claim() as claim:
        assert claim.ticket.id == later.id
        claim.release("soon", delay_s=0.05, waited=True)
    assert queue.get(later.id).waits == 1
    assert queue.claim() is None
    time.sleep(0.12)
    with queue.claim() as claim:
        assert claim.ticket.id == later.id
        claim.done({})
    done = queue.get(later.id)
    assert done is not None
    assert done.waits == 0
    assert done.crashes == 0


def test_other_outcomes_reset_waits_and_crashes(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    for outcome in ("done", "needs_you", "failed", "cancelled"):
        ticket = queue.add(outcome)
        with queue.claim() as claim:
            claim.release("providers down", delay_s=0, waited=True)
        assert queue.get(ticket.id).waits == 1
        with queue.claim() as claim:
            assert claim.ticket.id == ticket.id
            if outcome == "done":
                claim.done({})
            elif outcome == "needs_you":
                claim.needs_you({"interrupt_id": None, "kind": "ask"})
            elif outcome == "failed":
                claim.failed("bad")
            else:
                claim.cancelled()
        after = queue.get(ticket.id)
        assert after is not None
        assert after.waits == 0
        assert after.crashes == 0

    released = queue.add("released")
    with queue.claim() as claim:
        claim.release("providers down", delay_s=0, waited=True)
    assert queue.get(released.id).waits == 1
    with queue.claim() as claim:
        assert claim.ticket.id == released.id
        claim.release("ctrl-c")
    after_release = queue.get(released.id)
    assert after_release is not None
    assert after_release.waits == 0
    assert after_release.crashes == 0
    queue.cancel(released.id)


def test_new_generation_increments_only_while_claim_is_held(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("generation")
    with queue.claim() as claim:
        assert claim.ticket.generation == 0
        assert claim.new_generation() == 1
        assert claim.ticket.generation == 1
        assert queue.get(ticket.id).generation == 1
        assert claim.new_generation() == 2
        claim.done({})
    after = queue.get(ticket.id)
    assert after is not None
    assert after.generation == 2
    with pytest.raises(StateError):
        claim.new_generation()


def test_lock_file_is_never_deleted_and_modes_are_private(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    queue = TicketQueue(state)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "queue.db").stat().st_mode) == 0o600
    ticket = queue.add("modes")
    with queue.claim() as claim:
        lock_path = state / "locks" / f"{ticket.id}.lock"
        assert lock_path.exists()
        claim.done({})
    assert lock_path.exists()
    assert stat.S_IMODE((state / "queue.db").stat().st_mode) == 0o600


def test_events_are_recorded_in_order(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("events")
    with queue.claim() as claim:
        claim.done({"ok": True})
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert kinds == ["created", "claimed", "done"]
    assert queue.events("t-00000000") == []


def test_public_add_event(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("events")
    queue.add_event(ticket.id, "note", {"value": 1})
    events = queue.events(ticket.id)
    assert events[-1].kind == "note"
    assert events[-1].data == {"value": 1}


def test_retry_requested_persists_until_new_generation_and_migrates(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state)
    ticket = queue.add("retry flag")
    with queue.claim() as claim:
        claim.failed("broken")
    retried = queue.retry(ticket.id)
    assert retried.retry_requested is True
    priority = queue.set_priority(ticket.id, "high")
    assert priority.retry_requested is True
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == ticket.id
    assert claim.ticket.retry_requested is True
    assert claim.new_generation() == 1
    after = queue.get(ticket.id)
    assert after is not None
    assert after.generation == 1
    assert after.retry_requested is False
    claim.release("done with test")

    old_state = tmp_path / "old-state"
    old_queue = TicketQueue(old_state)
    old_ticket = old_queue.add("old database")
    import sqlite3
    with sqlite3.connect(old_state / "queue.db") as conn:
        conn.execute("ALTER TABLE tickets DROP COLUMN retry_requested")
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(tickets)").fetchall()
        }
        assert "retry_requested" not in columns
    migrated = TicketQueue(old_state)
    loaded = migrated.get(old_ticket.id)
    assert loaded is not None
    assert loaded.retry_requested is False
    with migrated.claim() as claim:
        claim.failed("x")
    assert migrated.retry(old_ticket.id).retry_requested is True


def test_retry_requested_is_cleared_by_an_outcome_but_survives_a_release(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    for outcome in ("done", "needs_you", "failed", "cancelled", "release"):
        ticket = queue.add(f"clear-{outcome}")
        with queue.claim() as claim:
            claim.failed("seed")
        assert queue.retry(ticket.id).retry_requested is True
        claim = queue.claim()
        assert claim is not None
        assert claim.ticket.retry_requested is True
        if outcome == "done":
            claim.done({})
        elif outcome == "needs_you":
            claim.needs_you({"interrupt_id": None, "kind": "ask", "question": "?"})
        elif outcome == "failed":
            claim.failed("x")
        elif outcome == "cancelled":
            claim.cancelled()
        else:
            claim.release("later")
        after = queue.get(ticket.id)
        assert after is not None
        assert after.retry_requested is (outcome == "release")
        if after.state == "queued":
            queue.cancel(ticket.id)


def test_crash_limit_reports_crashed_ticket_for_worker_securing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    queue = TicketQueue(state, crash_claims=1)
    ticket = queue.add("crash limit")
    ctx = mp.get_context("spawn")
    process, held_id = _start_claim_process(ctx, state)
    assert held_id == ticket.id
    _kill_process(process)
    again = TicketQueue(state, crash_claims=1)
    assert again.claim() is None
    failed = again.get(ticket.id)
    assert failed is not None and failed.state == "failed"
    assert "crash limit" in (failed.error or "")
    assert again.take_crashed() == [ticket.id]
    assert again.take_crashed() == [ticket.id]
    again.clear_crashed(ticket.id)
    assert again.take_crashed() == []
    assert TicketQueue(state, crash_claims=1).take_crashed() == []


def test_add_warning_updates_error_or_question_without_changing_state(
    tmp_path: Path,
) -> None:
    queue = TicketQueue(tmp_path / "state")
    sentence = "The worktree may not be safe for git: boom. Do not run git there."
    waiting = queue.add("waiting")
    question = {"interrupt_id": None, "kind": "ask", "question": "?", "context": {}}
    with queue.claim() as claim:
        claim.needs_you(question)
    updated = queue.add_warning(waiting.id, sentence)
    assert updated is not None and updated.state == "needs_you"
    assert updated.question is not None
    assert updated.question["context"]["warning"] == sentence
    again = queue.add_warning(waiting.id, sentence)
    assert again is not None
    assert again.question["context"]["warning"] == sentence

    failed = queue.add("failed")
    with queue.claim() as claim:
        claim.failed("broken")
    updated_failed = queue.add_warning(failed.id, sentence)
    assert updated_failed is not None and updated_failed.state == "failed"
    assert updated_failed.error == "broken " + sentence
    assert queue.add_warning("missing", sentence) is None


def test_constructor_rejects_negative_subticket_limits(tmp_path: Path) -> None:
    for kwargs in (
        {"subtickets_per_split": -1},
        {"split_depth": -1},
        {"followups_per_ticket": -1},
        {"followup_depth": -1},
        {"crash_claims": -1},
    ):
        with pytest.raises(ValueError):
            TicketQueue(tmp_path / "state", **kwargs)


def test_add_subticket_inherits_fields_and_is_idempotent(tmp_path: Path) -> None:
    queue = TicketQueue(
        tmp_path / "state", subtickets_per_split=2, split_depth=2,
    )
    parent = queue.add(
        "parent", details="parent details", repo="/tmp/repo",
        checks=["make test"], project_id="p1", start="now",
        fields={"a": 1}, assumptions=["assume a"], priority="low",
        kind="research", template="bug",
    )
    child_id = queue.add_subticket(
        parent.id, "split:s1#0", "child", "child details",
    )
    child = queue.get(child_id)
    assert child is not None
    assert re.fullmatch(r"t-[0-9a-f]{8}", child.id)
    assert child.parent_id == parent.id
    assert child.depth == 1
    assert child.priority == "high"
    assert child.kind == "work"
    assert child.template == "free"
    assert child.fields == {}
    assert child.assumptions == []
    assert child.repo == parent.repo
    assert child.checks == parent.checks
    assert child.project_id == parent.project_id
    assert child.start == "now"
    assert child.state == "queued"
    assert child.phase == "work"
    assert child.title == "child"
    assert child.details == "child details"
    created = [
        event for event in queue.events(child_id) if event.kind == "created"
    ]
    assert created[-1].data == {
        "parent_id": parent.id, "key": "split:s1#0", "priority": "high",
    }
    again = queue.add_subticket(parent, "split:s1#0", "changed", "changed")
    assert again == child_id
    assert queue.get(child_id).title == "child"

    auto_parent = queue.add("auto parent", start="auto")
    auto_child = queue.add_subticket(auto_parent.id, "split:s2#0", "a", "d")
    assert queue.get(auto_child).start == "auto"
    hold_parent = queue.add("hold parent", start="hold")
    hold_child = queue.add_subticket(hold_parent.id, "split:s3#0", "h", "d")
    assert queue.get(hold_child).start == "auto"

    with pytest.raises(ValueError):
        queue.add_subticket("t-00000000", "split:x#0", "x", "")
    with pytest.raises(ValueError):
        queue.add_subticket(parent.id, "", "x", "")


def test_subticket_limits_and_namespaces_are_independent(tmp_path: Path) -> None:
    queue = TicketQueue(
        tmp_path / "state", followups_per_ticket=2, followup_depth=1,
        subtickets_per_split=2, split_depth=2,
    )
    parent = queue.add("parent")
    queue.add_followup(parent.id, "fu-1", "f1", "")
    queue.add_followup(parent.id, "fu-2", "f2", "")
    with pytest.raises(ValueError):
        queue.add_followup(parent.id, "fu-3", "f3", "")
    first = queue.add_subticket(parent.id, "split:p#0", "s1", "")
    second = queue.add_subticket(parent.id, "split:p#1", "s2", "")
    with pytest.raises(ValueError):
        queue.add_subticket(parent.id, "split:p#2", "s3", "")
    assert queue.add_subticket(parent.id, "split:p#0", "dup", "") == first
    assert queue.add_subticket(parent.id, "split:p#1", "dup", "") == second

    other = queue.add("other")
    queue.add_subticket(other.id, "split:o#0", "o1", "")
    queue.add_subticket(other.id, "split:o#1", "o2", "")
    queue.add_followup(other.id, "fu-o-1", "fo1", "")
    queue.add_followup(other.id, "fu-o-2", "fo2", "")
    with pytest.raises(ValueError):
        queue.add_followup(other.id, "fu-o-3", "fo3", "")


def test_subticket_depth_limit(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state", split_depth=2)
    root = queue.add("root")
    child = queue.add_subticket(root.id, "split:r#0", "child", "")
    grandchild = queue.add_subticket(child, "split:r#1", "grandchild", "")
    assert queue.get(child).depth == 1
    assert queue.get(grandchild).depth == 2
    with pytest.raises(ValueError):
        queue.add_subticket(grandchild, "split:r#2", "great grandchild", "")

    shallow = TicketQueue(tmp_path / "shallow", split_depth=0)
    shallow_root = shallow.add("root")
    with pytest.raises(ValueError):
        shallow.add_subticket(shallow_root.id, "split:r#0", "child", "")


def test_verify_children_matches_only_own_children(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    first = queue.add("first")
    second = queue.add("second")
    a = queue.add_subticket(first.id, "split:a#0", "a", "")
    b = queue.add_subticket(first.id, "split:a#1", "b", "")
    c = queue.add_subticket(second.id, "split:b#0", "c", "")
    assert queue.verify_children(first.id, [a, b, c, "t-00000000"]) == {a, b}
    assert queue.verify_children(first.id, [a, a, b]) == {a, b}
    assert queue.verify_children(first.id, []) == set()
    assert queue.verify_children(second.id, [a, c]) == {c}


def test_request_split_queues_subdivide_phase_and_is_guarded(
    tmp_path: Path,
) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("split me", start="now")
    queue.set_pipeline_hash(ticket.id, "hash-old")
    with queue.claim() as claim:
        assert claim.ticket.id == ticket.id
        assert claim.ticket.generation == 0
        assert claim.ticket.phase == "work"
        claim.request_split("too big for one run")
        after = queue.get(ticket.id)
        assert after is not None
        assert after.state == "queued"
        assert after.phase == "subdivide"
        assert after.generation == 1
        assert after.pipeline_hash is None
        assert after.result == {
            "status": "split_requested", "reason": "too big for one run",
        }
        assert after.start == "now"
        events = queue.events(ticket.id)
        assert events[-1].kind == "split_requested"
        assert events[-1].data == {
            "reason": "too big for one run", "generation": 1,
        }
        with pytest.raises(StateError):
            claim.request_split("again")

    with queue.claim() as reclaim:
        assert reclaim.ticket.id == ticket.id
        assert reclaim.ticket.phase == "subdivide"
        assert reclaim.ticket.generation == 1
        reclaim.release("later")
    assert queue.get(ticket.id).phase == "subdivide"
    assert queue.get(ticket.id).generation == 1


def test_request_split_flips_to_cancelled_when_cancel_requested(
    tmp_path: Path,
) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("cancel me", start="now")
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == ticket.id
    queue.cancel(ticket.id)
    assert queue.get(ticket.id).cancel_requested is True
    claim.request_split("too big")
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "cancelled"
    assert after.phase == "work"
    assert after.generation == 0
    assert after.result is None
    assert after.error is None
    assert after.start == "auto"
    assert after.cancel_requested is False
    assert queue.events(ticket.id)[-1].kind == "cancelled"
    assert all(
        event.kind != "split_requested" for event in queue.events(ticket.id)
    )


def test_claim_split_is_terminal_with_event_and_resets(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("terminal", start="now")
    claim = queue.claim()
    assert claim is not None
    assert claim.ticket.id == ticket.id
    result = {
        "status": "split",
        "reason": "two parts",
        "children": [
            {"id": "t-11111111", "title": "one"},
            {"id": "t-22222222", "title": "two"},
        ],
    }
    claim.split(result)
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "split"
    assert after.result == result
    assert after.error is None
    assert after.start == "auto"
    assert after.crashes == 0
    assert after.waits == 0
    assert after.retry_requested is False
    events = queue.events(ticket.id)
    assert events[-1].kind == "split"
    assert events[-1].data == {
        "children": result["children"], "reason": "two parts",
    }
    assert [item.id for item in queue.list(state="split")] == [ticket.id]
    with pytest.raises(StateError):
        claim.split(result)
    with pytest.raises(StateError):
        queue.retry(ticket.id)
    with pytest.raises(StateError):
        queue.cancel(ticket.id)
    with pytest.raises(StateError):
        queue.answer(ticket.id, "nope")


def test_state_and_phase_checks_accept_split_only(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("checks")
    with queue.transaction() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE tickets SET state = 'bogus' WHERE id = ?", (ticket.id,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE tickets SET phase = 'bogus' WHERE id = ?", (ticket.id,),
            )
        conn.execute(
            "UPDATE tickets SET state = 'split' WHERE id = ?", (ticket.id,),
        )
        conn.execute(
            "UPDATE tickets SET phase = 'subdivide' WHERE id = ?", (ticket.id,),
        )
        row = conn.execute(
            "SELECT state, phase FROM tickets WHERE id = ?", (ticket.id,),
        ).fetchone()
        assert (row["state"], row["phase"]) == ("split", "subdivide")
