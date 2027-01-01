from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from factory_graph.contracts import Status
from test_graph import (
    Session,
    build_callback,
    make_env,
    plan_output,
    requests_for,
    rr,
)


class Crash(BaseException):
    pass


class TurnsRecorder:
    def __init__(self) -> None:
        self.starts: list[tuple[str, dict[str, Any]]] = []
        self.finished: list[tuple[str, dict[str, Any]]] = []
        self.events: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def run_started(self, *, key: str, **data: Any) -> int:
        self.starts.append((key, data))
        return len(self.starts)

    def run_finished(self, key: str, **data: Any) -> None:
        self.finished.append((key, data))

    def event(self, kind: str, data: dict[str, Any], **where: Any) -> None:
        self.events.append((kind, data, where))


def turns_cb(error: str = "max turns exceeded (150)"):
    def callback(request: Any) -> Any:
        return rr(request, None, text="partial work", status=Status.TURNS, error=error)
    return callback


def plan_cb():
    return lambda request: rr(request, plan_output([]), text="plan")


def recorded_env(tmp_path: Path, *, continuations: int = 2):
    env = make_env(tmp_path)
    recorder = TurnsRecorder()
    env.deps = replace(
        env.deps,
        recorder=recorder,
        max_turn_continuations=continuations,
    )
    env.harness.script[("build", 0)] = build_callback(env.ws)
    return env, recorder


def test_turns_twice_then_ok_one_run_row_and_events(tmp_path: Path) -> None:
    env, recorder = recorded_env(tmp_path)
    env.harness.script[("lead", 0)] = turns_cb()
    env.harness.script[("lead", 1)] = turns_cb()
    env.harness.script[("lead", 2)] = plan_cb()
    session = Session(tmp_path, env)
    session.start()
    result = session.result()
    assert result is not None and result[0] == "integrated"
    values = session.values()

    leads = requests_for(env, "lead")
    assert len(leads) == 3
    session_id = leads[0].session_id
    assert all(request.session_id == session_id for request in leads)
    assert values["continuations"][session_id] == 2

    run = session.values()["result"]["runs"][0]
    assert run["role"] == "lead"
    assert run["session_id"] == session_id
    assert run["status"] == "ok"
    assert run["continuations"] == 2
    assert len([row for row in values["runs"] if row["role"] == "lead"]) == 1

    turn_events = [
        data for kind, data, _where in recorder.events if kind == "turn_continued"
    ]
    assert turn_events == [
        {"role": "lead", "session_id": session_id, "continuation": 1},
        {"role": "lead", "session_id": session_id, "continuation": 2},
    ]
    starts = [key for key, _data in recorder.starts if key == session_id]
    assert len(starts) == 3
    finishes = [data for key, data in recorder.finished if key == session_id]
    assert len(finishes) == 1 and finishes[0]["state"] == "ok"
    session.close()


def test_three_turns_exhausts_bound_and_ask_names_turns_and_continuations(
    tmp_path: Path,
) -> None:
    env, recorder = recorded_env(tmp_path)
    for index in range(3):
        env.harness.script[("lead", index)] = turns_cb()
    session = Session(tmp_path, env)
    session.start()
    question = session.pending()
    assert question is not None
    assert question["kind"] == "retry"
    assert "lead hit the turn limit: max turns exceeded" in question["question"]
    assert "150 turns, 2 continuations" in question["question"]
    assert "Suggested answer: retry or abandon." in question["question"]
    leads = requests_for(env, "lead")
    assert len(leads) == 3
    assert len({request.session_id for request in leads}) == 1
    session_id = leads[0].session_id
    values = session.values()
    assert values["continuations"][session_id] == 2
    assert values["rejections"] == 0
    assert question["context"]["run"]["status"] == "turns"
    assert question["context"]["run"]["continuations"] == 2
    turn_events = [
        data for kind, data, _where in recorder.events if kind == "turn_continued"
    ]
    assert [event["continuation"] for event in turn_events] == [1, 2]
    session.close()


def test_zero_continuations_asks_on_first_turns(tmp_path: Path) -> None:
    env, recorder = recorded_env(tmp_path, continuations=0)
    env.harness.script[("lead", 0)] = turns_cb()
    session = Session(tmp_path, env)
    session.start()
    question = session.pending()
    assert question is not None
    assert question["kind"] == "retry"
    assert "lead hit the turn limit: max turns exceeded" in question["question"]
    assert "150 turns, 0 continuations" in question["question"]
    leads = requests_for(env, "lead")
    assert len(leads) == 1
    session_id = leads[0].session_id
    assert session.values()["continuations"][session_id] == 0
    assert session.values()["attempts"]["lead"] == 1
    assert not [
        data for kind, data, _where in recorder.events if kind == "turn_continued"
    ]
    session.close()


def test_retry_answer_fresh_session_gets_full_continuation_budget(
    tmp_path: Path,
) -> None:
    env, recorder = recorded_env(tmp_path)
    for index in range(3):
        env.harness.script[("lead", index)] = turns_cb()
    env.harness.script[("lead", 3)] = turns_cb()
    env.harness.script[("lead", 4)] = turns_cb()
    env.harness.script[("lead", 5)] = plan_cb()
    session = Session(tmp_path, env)
    session.start()
    first_question = session.pending()
    assert first_question is not None
    assert first_question["kind"] == "retry"
    first_session = requests_for(env, "lead")[0].session_id
    assert session.values()["continuations"][first_session] == 2

    session.resume("retry")
    result = session.result()
    assert result is not None and result[0] == "integrated"
    leads = requests_for(env, "lead")
    assert len(leads) == 6
    old_ids = {request.session_id for request in leads[:3]}
    new_ids = {request.session_id for request in leads[3:]}
    assert len(old_ids) == 1 and len(new_ids) == 1
    old_id = next(iter(old_ids))
    new_id = next(iter(new_ids))
    assert old_id != new_id
    assert new_id.endswith("-1")
    assert session.values()["continuations"][old_id] == 2
    assert session.values()["continuations"][new_id] == 2
    new_events = [
        data for kind, data, _where in recorder.events
        if kind == "turn_continued" and data["session_id"] == new_id
    ]
    assert [event["continuation"] for event in new_events] == [1, 2]
    lead_runs = [row for row in session.values()["runs"] if row["role"] == "lead"]
    assert [(row["session_id"], row["status"], row["continuations"]) for row in lead_runs] == [
        (old_id, "turns", 2),
        (new_id, "ok", 2),
    ]
    session.close()


def test_crash_mid_continuation_replays_same_session_and_stays_bounded(
    tmp_path: Path,
) -> None:
    env, recorder = recorded_env(tmp_path)

    def crash(request: Any) -> Any:
        raise Crash()

    env.harness.script[("lead", 0)] = turns_cb()
    env.harness.script[("lead", 1)] = crash
    for index in (2, 3, 4, 5):
        env.harness.script[("lead", index)] = turns_cb()
    session = Session(tmp_path, env)
    try:
        session.start()
        raise AssertionError("expected Crash")
    except Crash:
        pass
    session.reopen()
    session.invoke_none()
    question = session.pending()
    assert question is not None
    assert question["kind"] == "retry"
    leads = requests_for(env, "lead")
    assert len(leads) == 5
    session_id = leads[0].session_id
    assert all(request.session_id == session_id for request in leads)
    assert session.values()["continuations"][session_id] == 2
    assert "2 continuations" in question["question"]
    turn_events = [
        data for kind, data, _where in recorder.events if kind == "turn_continued"
    ]
    assert max(event["continuation"] for event in turn_events) == 2
    session.close()
