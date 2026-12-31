"""A ticket that plans an app: a list of tickets that the user accepts once, and that then run in order."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from factory_graph import config as config_module
from factory_graph import graph, pipeline, templates
from factory_graph.agents import builtin_agents
from factory_graph.api import h_tickets
from factory_graph.api.server import RpcError
from factory_graph.app import load_prompt
from factory_graph.contracts import ModelRef, RoleResult, Status, Usage
from factory_graph.docstore import DocStore
from factory_graph.gitflow import GitWorkspace
from factory_graph.harness.fake import _default_result
from factory_graph.queue import TicketQueue

CONFIG = config_module.defaults()
AGENTS = builtin_agents(CONFIG)
PLAN = DocStore.builtin_pipelines()["plan"]
LIST = {
    "reason": "Una app de notas.", "checks": ["make test"], "subtickets": [
        {"title": f"Parte {n}", "details": f"Hacer {n}.", "acceptance": [f"{n} anda"]} for n in (1, 2, 3)
    ],
}


class World:
    def __init__(self, tmp_path: Path, checks: list[str] | None = None) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                 "commit", "-q", "--allow-empty", "-m", "start"]):
            subprocess.run(["git", *args], cwd=repo, check=True)
        self.queue = TicketQueue(tmp_path / "state")
        self.ticket = self.queue.add(
            "Notas", "## Description\n\nUna app de notas", repo=str(repo), project_id="web", kind="plan", template="plan",
            start="now", priority="normal",
        )
        self.asked: list[Any] = []
        self.lists = [LIST]
        self.saver, self.workspace = InMemorySaver(), GitWorkspace(tmp_path / "state", "dev")
        self.checks, self.repo = checks or [], repo

    def run(self, request: Any) -> RoleResult:
        self.asked.append(request)
        if request.output.value == "split":
            output = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        else:
            output = {**_default_result(request).output, "summary": f"SAID BY {request.role}"}
        return RoleResult(Status.OK, "", output, request.session_id, Usage(), "m")

    def go(self, reply: Any = None) -> dict[str, Any]:
        flow = pipeline.compile(PLAN, AGENTS)
        roles = {n: CONFIG.roles[r] for n, r in flow.roles.items()}
        deps = graph.GraphDeps(
            harness_for=lambda key: self, model_for=lambda key: ModelRef("p", "m"),
            prompt_for=lambda key: load_prompt("lead"), workspace=self.workspace, checks=None,
            follow_ups=SimpleNamespace(add=lambda *a: "x"), limits=CONFIG.limits, check_timeout_s=5, roles=roles,
            subtickets=SimpleNamespace(add=self.queue.add_subticket),
        )
        compiled = graph.build_graph(deps, self.saver, flow)
        thread = graph.thread_config(self.ticket.id, 0)
        first = graph.initial_state(
            self.ticket.id, 0, self.ticket.title, self.ticket.details, self.repo, self.checks, kind="plan", template="plan",
        )
        compiled.invoke(first if reply is None else Command(resume=reply), thread, durability="sync")
        snapshot = compiled.get_state(thread)
        return graph.pending_question(snapshot) or {"outcome": graph.outcome(snapshot.values), "state": snapshot.values}


def _children(world: World) -> list[Any]:
    return sorted((t for t in world.queue.list() if t.parent_id == world.ticket.id), key=lambda t: t.title)


def test_the_user_reads_the_list_once_and_then_the_tickets_exist(tmp_path) -> None:
    world = World(tmp_path)
    question = world.go()
    assert question["kind"] == "approval" and _children(world) == []
    shown = question["context"]["plan"]
    assert [t["title"] for t in shown["tickets"]] == ["Parte 1", "Parte 2", "Parte 3"] and shown["checks"] == ["make test"]
    scope, architecture, planner = world.asked
    assert "SAID BY" not in scope.task and "whole app" in scope.task
    assert "SAID BY scope" in architecture.task
    assert "SAID BY scope" in planner.task and "SAID BY architecture" in planner.task and "20 at most" in planner.task

    ended = world.go({"decision": "approve", "text": "approve"})
    assert ended["outcome"][0] == "split" and len(world.asked) == 3
    children = _children(world)
    assert [c.title for c in children] == ["Parte 1", "Parte 2", "Parte 3"]
    assert {(c.kind, c.template, c.priority, c.start, c.depth) for c in children} == {("work", "free", "normal", "now", 1)}
    assert "- 1 anda" in children[0].details and "Ticket 1 of 3 of the plan" in children[0].details


def test_a_list_that_the_user_sends_back_is_made_again(tmp_path) -> None:
    world = World(tmp_path)
    world.lists = [LIST, {**LIST, "subtickets": LIST["subtickets"][:1]}]
    world.go()
    question = world.go({"decision": "reject", "text": "Menos tickets"})
    assert question["kind"] == "approval" and len(question["context"]["plan"]["tickets"]) == 1
    again = world.asked[-1].task
    assert "Menos tickets" in again and "The list you made before" in again and "Parte 3" in again
    assert len(world.asked) == 4 and _children(world) == []     # scope and architecture stand


def test_a_list_over_the_limit_is_not_queued(tmp_path) -> None:
    world = World(tmp_path)
    world.lists = [{**LIST, "subtickets": LIST["subtickets"] * 7}]
    assert world.go()["kind"] == "retry" and _children(world) == []


def test_the_checks_of_the_project_stand(tmp_path) -> None:
    world = World(tmp_path, checks=["make all"])
    assert world.go()["context"]["plan"]["checks"] == []
    assert "leave `checks` empty" in world.asked[-1].task


# --- the queue ---------------------------------------------------------------------------------------------------

def _parts(queue: TicketQueue, parent: str, n: int = 3) -> list[str]:
    return [queue.add_subticket(parent, f"split:s#{i}", f"p{i}", "") for i in range(n)]


def _end(queue: TicketQueue, ticket: str, how: str) -> None:
    with queue.claim(ticket) as claim:
        {"done": lambda: claim.done({}), "failed": lambda: claim.failed("x"),
         "asks": lambda: claim.needs_you({"interrupt_id": "i", "kind": "question", "question": "?"}),
         "split": lambda: claim.split({"children": []})}[how]()


def test_each_ticket_of_a_plan_waits_for_the_one_before(tmp_path) -> None:
    queue = TicketQueue(tmp_path, split_depth=2)
    plan = queue.add("app", repo=str(tmp_path), project_id="web", kind="plan", template="plan")
    one, two, three = _parts(queue, plan.id)
    other = queue.add("other", repo=str(tmp_path), project_id="web", priority="low").id
    _end(queue, plan.id, "split")

    def turn() -> str | None:
        return queue.next_for("web", "auto", "9999")
    assert turn() == one and queue.waits_for(two) == {"id": one, "title": "p0"} and queue.waits_for(one) is None
    for how in ("asks", "failed"):
        if how == "failed":
            queue.answer(one, "go on", interrupt_id="i")
        _end(queue, one, how)
        assert turn() == other                              # the work that does not depend on it goes on
    queue.retry(one)
    _end(queue, one, "split")                               # the lead split it: its parts come before the next one
    inner = _parts(queue, one, 1)[0]
    assert turn() == inner and queue.waits_for(two) == {"id": inner, "title": "p0"}
    _end(queue, inner, "done")
    assert turn() == two
    queue.cancel(two)                                       # the user does not want it: the rest goes on
    assert turn() == three


def test_the_limits_of_a_plan_and_of_a_split_are_apart(tmp_path) -> None:
    queue = TicketQueue(tmp_path, subtickets_per_split=2, tickets_per_plan=3)
    plan = queue.add("app", project_id="web", kind="plan", template="plan")
    work = queue.add("work", project_id="web")
    assert len(_parts(queue, plan.id, 3)) == 3 and queue.get(plan.id).kind == queue.get(plan.id).template == "plan"
    with pytest.raises(ValueError, match="limit 2"):
        _parts(queue, work.id, 3)


# --- the documents and the API ------------------------------------------------------------------------------------

@pytest.mark.parametrize("change", [
    lambda d: d["nodes"].append({"id": "checks", "type": "checks"}),
    lambda d: d["nodes"][0].update(agent="build"),
    lambda d: d["nodes"][0].update(agent="qa"),
    lambda d: d["nodes"][1].update(agent="planner"),
    lambda d: d["edges"].__setitem__(2, {"from": "tickets", "on": "ok", "to": "queue"}),
    lambda d: d["edges"].__setitem__(4, {"from": "accept", "on": "rejected", "to": "queue"}),
])
def test_a_plan_never_reaches_the_queue_without_the_user(change) -> None:
    doc = PLAN.model_dump(mode="json", by_alias=True)
    change(doc)
    assert any(i.severity == "error" for i in pipeline.validate(doc, AGENTS))
    assert not any(i.severity == "error" for i in pipeline.validate(PLAN, AGENTS))


def test_the_form_of_a_plan() -> None:
    assert templates.kind_of("plan") == "plan"
    assert templates.validate("plan", "Notas", {"description": "x", "must": ["guardar"], "stack": "Python"}) == []
    assert [i.path for i in templates.validate("plan", "Notas", {})] == ["fields.description"]


@pytest.mark.parametrize(("own", "expected"), [([], ["make test"]), (["make all"], None)])
def test_accepting_a_plan_gives_its_checks_to_a_project_without_any(tmp_path, monkeypatch, own, expected) -> None:
    queue = TicketQueue(tmp_path)
    ticket = queue.add("app", project_id="web", kind="plan", template="plan", start="now")
    with queue.claim(ticket.id) as claim:
        claim.needs_you({"interrupt_id": "i", "kind": "approval", "question": "?", "context": {
            "tree": "a" * 40, "plan": {"checks": ["make test"], "tickets": []}}})
    saved: list[Any] = []
    doc = SimpleNamespace(id="web", checks=own, model_copy=lambda update: update)
    ctx = SimpleNamespace(context=SimpleNamespace(
        queue=queue, scheduler=SimpleNamespace(kick=lambda: None),
        projects=SimpleNamespace(get=lambda _id: SimpleNamespace(doc=doc, hash="h"), update=lambda new, _h: saved.append(new)),
    ))
    monkeypatch.setattr(h_tickets, "_changed", lambda _ctx, found: found)
    params = SimpleNamespace(id=ticket.id, interrupt_id="old", tree="a" * 40)
    with pytest.raises(RpcError):
        h_tickets.ticket_approve(ctx, params)
    assert saved == []
    params.interrupt_id = "i"
    h_tickets.ticket_approve(ctx, params)
    assert saved == ([{"checks": expected}] if expected else []) and queue.get(ticket.id).state == "queued"


def test_a_plan_survives_in_a_file_that_an_older_factory_can_open(tmp_path) -> None:
    queue = TicketQueue(tmp_path)
    plan = queue.add("app", project_id="web", kind="plan", template="plan", fields={"description": "x"})
    with queue._connect() as conn:
        kept = conn.execute("SELECT kind, template, plan FROM tickets").fetchone()
        assert tuple(kept) == ("research", "research", 1) and conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert TicketQueue(tmp_path).get(plan.id).template == "plan"
