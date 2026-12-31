"""What the service repairs by itself, and what it never does without the user."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from factory_graph import graph, rescue
from factory_graph.autofix import MAX_FIXES, Step, decide
from factory_graph.contracts import RoleResult, Status, Usage
from factory_graph.harness.native import stopped_text
from factory_graph.notify import build_notice
from factory_graph.queue import TicketQueue
from factory_graph.stops import Stops

from test_rescue import World, repo  # noqa: F401

GUIDANCE = {"kind": "guidance", "to": "Start with a.py"}
PREPARE = {"kind": "prepare", "to": "uv sync --frozen", "key": "a" * 32, "files": ["uv.lock"], "changed": [], "folders": []}
CHECKS = {"kind": "checks", "from": ["make test"], "to": ["true"]}
ABLE = {"tree": "t0", "stronger": True, "split": True}


def stop(kind: str = "retry", *changes: dict[str, Any], why: str = "Because.", auto: Any = None, **context: Any) -> dict[str, Any]:
    return {"interrupt_id": "i", "kind": kind, "question": "q", "context": {
        "changes": list(changes), "diagnosis": {"what": "w", "why": why} if why else {"error": "no answer"},
        "auto": ABLE if auto is None else auto, **context,
    }}


def answer(question: dict[str, Any], past: Any = (), **more: Any) -> Any:
    return decide(question, question["context"]["changes"], past=past, **more)


def done(step: Step) -> dict[str, Any]:
    return {"step": step.name, "mark": list(step.mark), "interrupt_id": "before"}


@pytest.mark.parametrize(("question", "reason"), [
    (stop("question"), "person"),
    (stop("approval"), "person"),
    (stop("providers_unavailable"), "person"),
    (stop("split_depth"), "person"),
    (stop("retry", GUIDANCE, error=stopped_text("install the packages")), "person"),      # watch.py said so
    (stop("checks_blocked", CHECKS), "permission"),
    (stop("checks_blocked", {"kind": "path", "tool": "node", "to": "/opt/node"}), "permission"),
    (stop("checks_blocked", {**PREPARE, "changed": ["uv.lock"]}), "permission"),            # a package of the ticket
    (stop("retry", GUIDANCE, CHECKS), "permission"),                                        # nothing is done by halves
    (stop("retry", {"kind": "something new"}), "permission"),
    (stop("checks_blocked", auto={"tree": "t0"}), "nothing"),
    (stop("no_changes"), "nothing"),
])
def test_what_is_always_asked(question: dict[str, Any], reason: str) -> None:
    assert answer(question) == reason


def test_a_ticket_gets_a_repair_a_stronger_model_smaller_tickets_and_then_the_user() -> None:
    question, past, steps = stop("retry", GUIDANCE), [], []
    while isinstance(step := answer(question, past), Step):
        steps.append(step.name)
        past.append(done(step))
    assert steps == ["fix", "stronger", "split"] and step == "tries"


def test_a_ticket_that_moves_gets_three_repairs_at_most() -> None:
    past: list[dict[str, Any]] = []
    for n in range(MAX_FIXES):
        step = answer(stop("retry", GUIDANCE, auto={"tree": f"t{n}"}), past)
        assert isinstance(step, Step) and step.name == "fix"
        past.append(done(step))
    assert answer(stop("retry", GUIDANCE, auto={"tree": "t9"}), past) == "tries"


def test_the_reason_is_looked_for_once_more_when_nobody_found_it() -> None:
    question = stop("retry", why="")
    look = answer(question)
    assert look == Step("look")
    again = answer(question, [done(look)])
    assert isinstance(again, Step) and again.did == ("retry",)
    assert answer(stop("checks_blocked", why="", auto={"tree": "t0"}), [done(look)]) == "nothing"


def test_the_budget_and_a_repair_that_failed_end_it() -> None:
    question = stop("retry", GUIDANCE)
    assert answer(question, spent=30, budget=30) == "budget"
    assert isinstance(answer(question, spent=30, budget=0), Step)
    assert answer(question, [{"step": "failed", "interrupt_id": "i"}]) == "nothing"


# The 19 stops of the first real tickets (28 to 30 Dec 2026), each with the proposal it had, or, for the ones from
# before the diagnosis existed, the one that fits what stopped it. The last value: the tree when it stopped.
REAL = [
    ("t-24f1f273", "no_changes", [{"kind": "close"}], "why", "a"),
    ("t-d84dab3a", "no_changes", [], "why", "a"),                       # needs a computer with network: nobody can
    ("t-18ac3c04", "question", [], "why", "a"),
    ("t-7618686e", "round_limit", [PREPARE], "why", "a"),
    *[(t, "checks_blocked", [PREPARE], "why", "a") for t in (
        "t-08d69dc3", "t-b91ad901", "t-0c300570", "t-20f58230", "t-d744fea9", "t-450a403c")],
    ("t-b91ad901", "retry", [GUIDANCE], "why", "a"),
    ("t-0c300570", "retry", [GUIDANCE], "why", "b"),
    ("t-0c300570", "approval", [], "why", "c"),
    ("t-20f58230", "retry", [GUIDANCE], "why", "a"),
    ("t-20f58230", "retry", [GUIDANCE], "why", "a"),                    # the second build left nothing either
    ("t-20f58230", "retry", [GUIDANCE], "why", "b"),
    ("t-20f58230", "round_limit", [GUIDANCE], "why", "c"),
    ("t-312797d9", "retry", [], "", "b"),                               # the diagnosis ran out of turns
    ("t-312797d9", "retry", [GUIDANCE], "why", "b"),
]


def test_of_the_first_nineteen_real_stops_four_reach_the_user() -> None:
    """The fourth is the ticket that spent 48 million tokens without an end: there the limit is what has to act."""
    past: dict[str, list[dict[str, Any]]] = {}
    asked, steps = [], []
    for ticket, kind, changes, why, tree in REAL:
        question = stop(kind, *changes, why=why, auto={**ABLE, "tree": tree, "split": tree == "a"})
        step = answer(question, past.setdefault(ticket, []))
        steps.append(step if isinstance(step, str) else step.name)
        if isinstance(step, Step):
            past[ticket].append(done(step))
        else:
            asked.append((ticket, step))
    assert len(REAL) == 19
    assert asked == [("t-d84dab3a", "nothing"), ("t-18ac3c04", "person"), ("t-0c300570", "person"), ("t-20f58230", "tries")]
    assert steps[13:] == ["fix", "stronger", "fix", "tries", "look", "fix"]


# --- in the graph ------------------------------------------------------------------------------------------------

def _failing(world: World) -> None:
    real = world._run

    def run(request: Any) -> RoleResult:
        if request.role == "build":
            world.asked.append(request)
            return RoleResult(Status.FAILED, "", None, request.session_id, Usage(), "m", error="it did not work")
        return real(request)
    world.fake.run = run                                    # type: ignore[method-assign]


def test_a_stronger_model_goes_on_with_the_ticket(tmp_path, repo, monkeypatch) -> None:  # noqa: F811
    world = World(tmp_path, repo, ["true"])
    strong = SimpleNamespace(run=world._run)
    made = graph.GraphDeps
    monkeypatch.setattr(graph, "GraphDeps", lambda **kw: made(**kw, escalated_harness_for={"build": strong}.get))
    _failing(world)
    world.diagnosis = {"what": "w", "why": "y", "guidance": "Begin with new.txt"}
    question = world.go()
    able = question["context"]["auto"]
    assert question["kind"] == "retry" and able["stronger"] and able["split"] and able["tree"]
    question = world.go({"decision": "fix", "text": ""})
    assert question["context"]["auto"] == able                  # it moved nothing
    ended = world.go({"decision": "fix", "text": "", "how": "stronger"})
    assert ended["outcome"][0] == "integrated" and world.built == 1
    assert "Begin with new.txt" in world.asked[-3].task or any("Begin with new.txt" in r.task for r in world.asked)


def test_a_ticket_too_big_goes_back_to_the_lead_to_be_split(tmp_path, repo) -> None:  # noqa: F811
    world = World(tmp_path, repo, ["true"])
    _failing(world)
    question = world.go()
    assert not question["context"]["auto"]["stronger"]          # none is configured
    world.go({"decision": "fix", "text": "", "how": "split"})
    leads = [r for r in world.asked if r.role == "lead" and r.output.value == "plan"]
    assert len(leads) == 2 and "split it into smaller tickets" in leads[-1].task


def test_work_that_is_already_written_is_never_left_behind_by_a_split(tmp_path, repo) -> None:  # noqa: F811
    world = World(tmp_path, repo, ["test ! -f new.txt"])
    question = world.go()
    assert question["kind"] == "round_limit" and question["context"]["auto"]["split"] is False


# --- in the service ----------------------------------------------------------------------------------------------

def _service(tmp_path: Any, question: dict[str, Any], on_stop: str = "fix") -> tuple[TicketQueue, Stops, str, list[Any]]:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("x", repo=str(tmp_path), project_id="web", start="now")
    with queue.claim(ticket.id) as claim:
        assert claim is not None
        claim.needs_you(question)
    doc = SimpleNamespace(
        id="web", on_stop=on_stop, checks=["make test"], check_timeout_s=600, extra_ro_paths=[], network=None,
        model_copy=lambda update: SimpleNamespace(**{**vars(doc), **update}),
    )
    updates: list[Any] = []
    core = SimpleNamespace(
        queue=queue, state_dir=tmp_path / "state", projects=SimpleNamespace(
            get=lambda _id: SimpleNamespace(doc=doc, hash="h"), update=lambda new, _hash: updates.append(new)),
        config=SimpleNamespace(
            sandbox=SimpleNamespace(extra_ro_paths=(), command_timeout_s=600), limits=SimpleNamespace(auto_input_tokens=100)),
    )
    return queue, Stops(core), ticket.id, updates


def _notice(queue: TicketQueue, service: Stops, kind: str) -> Any:
    with queue._connect() as conn:
        row = conn.execute("SELECT * FROM events WHERE kind = ? ORDER BY seq DESC", (kind,)).fetchone()
    import json
    event = SimpleNamespace(kind=kind, data=json.loads(row["data"]), ticket_id=row["ticket_id"], project_id=row["project_id"])
    return build_notice(event, queue, None, service.calls)


def test_the_service_presses_the_button_writes_down_why_and_does_not_call_the_user(tmp_path) -> None:
    queue, service, ticket, updates = _service(tmp_path, stop("retry", GUIDANCE, {"kind": "timeout", "from": 600, "to": 1800}))
    assert _notice(queue, service, "needs_you") is None
    service.settle()
    found = queue.get(ticket)
    assert found.state == "queued" and found.answer["decision"] == "fix"
    assert [u.check_timeout_s for u in updates] == [1800]
    (repair,), recent, _spent = queue.repairs(ticket)
    assert (repair["what"], repair["why"], repair["did"]) == ("w", "Because.", ["guidance", "timeout"])
    assert recent == [repair]
    assert _notice(queue, service, "needs_you") is None         # read late: it has gone on
    assert _notice(queue, service, "auto_fix").data["code"] == "ticket_fixing"


@pytest.mark.parametrize("question", [stop("retry", CHECKS), stop("question")])
def test_the_user_is_called_when_only_they_can_go_on(tmp_path, question) -> None:
    queue, service, ticket, updates = _service(tmp_path, question)
    service.settle()
    found = queue.get(ticket)
    assert found.state == "needs_you" and not updates and queue.repairs(ticket)[0] == []
    assert _notice(queue, service, "needs_you").data["code"] == "ticket_needs_you"
    assert service.shown(found, {"question": found.question})["asks"] in ("permission", "person")


def test_a_project_that_wants_to_be_asked_is_asked(tmp_path) -> None:
    queue, service, ticket, _updates = _service(tmp_path, stop("retry", GUIDANCE), on_stop="ask")
    service.settle()
    found = queue.get(ticket)
    assert found.state == "needs_you" and _notice(queue, service, "needs_you") is not None
    assert service.shown(found, {"question": found.question})["asks"] is None


def test_a_repair_that_cannot_be_applied_is_tried_once_and_then_the_user_is_called(tmp_path, monkeypatch) -> None:
    queue, service, ticket, _updates = _service(tmp_path, stop("checks_blocked", PREPARE))
    monkeypatch.setattr(rescue, "allow", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    service.settle()
    service.settle()
    every, _recent, _spent = queue.repairs(ticket)
    assert [r["step"] for r in every] == ["failed"] and queue.get(ticket).state == "needs_you"
    assert _notice(queue, service, "auto_fix").data["code"] == "ticket_needs_you"


def test_a_ticket_read_while_the_service_answers_does_not_call_the_user(tmp_path) -> None:
    queue, service, ticket, _updates = _service(tmp_path, stop("retry", GUIDANCE, auto={"tree": "t0"}))
    before = queue.get(ticket)
    service.settle()
    assert not service.calls(before, "i") and service.shown(before, {"question": before.question})["asks"] is None


def test_an_answer_of_the_user_starts_the_count_again(tmp_path) -> None:
    queue, service, ticket, _updates = _service(tmp_path, stop("retry", GUIDANCE))
    service.settle()
    with queue.claim(ticket) as claim:
        claim.needs_you({**stop("retry", GUIDANCE, auto={"tree": "t0"}), "interrupt_id": "j"})
    service.settle()
    assert queue.get(ticket).state == "needs_you"               # the same again, and nothing else to try
    queue.answer(ticket, "do it like this", interrupt_id="j")
    every, recent, _spent = queue.repairs(ticket)
    assert len(every) == 1 and recent == []


def test_follow_ups_that_say_the_same_become_one_and_lose_nothing(tmp_path) -> None:
    queue = TicketQueue(tmp_path)
    one, two = (queue.add(name, repo=str(tmp_path), project_id="web").id for name in ("one", "two"))
    first = queue.add_followup(one, "k", "Show the builder's explanation on the stop card, not only in its details block", "FIRST")
    title = "Show the builder's no-changes explanation on the stop card, not only in the question details"
    assert queue.add_followup(two, "k", title, "SECOND") == first == queue.add_followup(two, "k", title, "SECOND")
    details = queue.get(first).details
    assert details.startswith("FIRST") and details.count("SECOND") == 1 and two in details
    assert queue.add_followup(two, "k2", "Harden the sigkill test in test_branch_engine.py", "") != first
    with queue.claim(first) as claim:                           # somebody works on it: the new one stands alone
        assert claim is not None
        assert queue.add_followup(two, "k3", title, "THIRD") != first
