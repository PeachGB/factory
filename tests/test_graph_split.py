from __future__ import annotations

import json
import os
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

import factory_graph.graph as graph_mod
from factory_graph import graph
from factory_graph.app import App
from factory_graph.assignment import assign
from factory_graph.config import load
from factory_graph.contracts import NullSubtickets, Output, RoleResult, Status, Usage
from factory_graph.docstore import DocStore
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.gitflow import GitWorkspace
from factory_graph.graph import outcome
from factory_graph.harness.fake import FakeHarness
from factory_graph.integration import Integration
from factory_graph.projects import ProjectStore
from factory_graph.queue import Claim, TicketQueue
from factory_graph.worker import Worker
from test_engine import Run, compiled
from test_graph import build_callback, make_env, plan_output, requests_for, rr


class FakeSubtickets:
    def __init__(self, existing: dict[str, str] | None = None) -> None:
        self.items: dict[str, str] = dict(existing or {})
        self.calls: list[dict[str, str]] = []

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        self.calls.append({
            "parent_id": parent_id,
            "key": key,
            "title": title,
            "details": details,
        })
        if key in self.items:
            return self.items[key]
        ticket_id = f"t-sub-{len(self.items) + 1}"
        self.items[key] = ticket_id
        return ticket_id


class QueueSubtickets:
    def __init__(self, queue: TicketQueue) -> None:
        self.queue = queue
        self.calls: list[dict[str, str]] = []

    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        self.calls.append({
            "parent_id": parent_id,
            "key": key,
            "title": title,
            "details": details,
        })
        return self.queue.add_subticket(parent_id, key, title, details)


def split_output(
    reason: str = "Needs two parts",
    subtickets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "reason": reason,
        "subtickets": subtickets if subtickets is not None else [
            {
                "title": "Part one",
                "details": "Do the first part.",
                "acceptance": ["first works"],
            },
            {
                "title": "Part two",
                "details": "Do the second part.",
                "acceptance": ["second works"],
            },
        ],
    }


def _limits(**overrides: int) -> types.SimpleNamespace:
    values = {
        "build_rounds": 1,
        "conflict_rounds": 0,
        "max_diff_chars": 200_000,
        "split_depth": 2,
        "subtickets_per_split": 4,
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _split_run(
    tmp_path: Path,
    subtickets: Any,
    *,
    split: dict[str, Any] | None = None,
    entry: Any | None = None,
    state: dict[str, Any] | None = None,
    manual: bool = False,
    **limit_overrides: int,
) -> Run:
    env = make_env(tmp_path, limits=_limits(**limit_overrides))
    run = Run(tmp_path, "subdivide", env=env, manual=manual, subtickets=subtickets)
    run.initial.update({
        "phase": "subdivide",
        "depth": 0,
        "split_reason": "Too big for one run",
        **(state or {}),
    })
    payload = split_output() if split is None else split
    run.env.harness.script[("split-plan", 0)] = entry or (
        lambda request: rr(request, payload, text="split")
    )
    return run


def _direct_split_node(port: Any, state: dict[str, Any]) -> tuple[dict[str, Any], graph.Flow]:
    flow = graph.Flow(compiled("subdivide"))
    deps = types.SimpleNamespace(subtickets=port, redact=lambda text: text)
    updates = graph_mod._split_node(deps, flow, state)
    return updates, flow


def test_outcome_split_arms_precede_failed() -> None:
    children = [{"id": "t-1", "title": "one"}]
    assert outcome({"split_children": children, "failed_reason": "boom"}) == ("split", None)
    assert outcome({"split_requested": {"reason": "too big"}}) == ("split_requested", "too big")
    assert outcome({
        "split_requested": {"reason": "too big"},
        "failed_reason": "boom",
    }) == ("split_requested", "too big")


def test_subdivide_flow_queues_children_and_finishes_split(tmp_path: Path) -> None:
    port = FakeSubtickets()
    run = _split_run(
        tmp_path,
        port,
        state={"depth": 1, "split_reason": "Needs two parts"},
        manual=True,
    )
    run.start()

    assert run.result() == ("split", None)
    assert run.pending() is None
    splitter_requests = requests_for(run.env, "split-plan")
    assert len(splitter_requests) == 1
    request = splitter_requests[0]
    assert "Ticket t-12345678: Add feature" in request.task
    assert "Why this is being split:\nNeeds two parts" in request.task
    assert "Produce a split of this ticket into at most 4 subtickets." in request.task
    assert "This ticket is at split depth 1 of 2." in request.task
    assert (
        "The subtickets run in the order you list them, one after another, "
        "each from the previous one's result."
    ) in request.task

    session_id = request.session_id
    assert [call["key"] for call in port.calls] == [
        f"split:{session_id}#0",
        f"split:{session_id}#1",
    ]
    assert [call["title"] for call in port.calls] == ["Part one", "Part two"]
    assert all(call["parent_id"] == "t-12345678" for call in port.calls)
    first = port.calls[0]["details"]
    assert first.startswith("Do the first part.\n\n## Acceptance criteria\n\n- first works\n\n--\n")
    assert (
        "Subticket 1 of 2 of ticket t-12345678 (Add feature), split because:\n"
        "Needs two parts"
    ) in first
    second = port.calls[1]["details"]
    assert "## Acceptance criteria\n\n- second works" in second
    assert "Subticket 2 of 2 of ticket t-12345678 (Add feature), split because:" in second

    values = run.values()
    expected_children = [
        {"id": "t-sub-1", "title": "Part one"},
        {"id": "t-sub-2", "title": "Part two"},
    ]
    assert values["split_children"] == expected_children
    result = values["result"]
    assert result["status"] == "split"
    assert result["reason"] == "Needs two parts"
    assert result["children"] == expected_children
    assert [run_entry["role"] for run_entry in result["runs"]] == ["split-plan"]
    stages = [data["node"] for kind, data in run.records.events if kind == "stage"]
    assert stages == ["prepare", "split-plan", "split"]
    run.close()


def test_subdivide_run_folds_a_change_into_the_splitter_task(tmp_path: Path) -> None:
    port = FakeSubtickets()
    run = _split_run(tmp_path, port)
    run.changes_port.add("Also rename the field")
    run.start()
    assert run.result() == ("split", None)
    task = requests_for(run.env, "split-plan")[0].task
    assert "Changes requested by the user:\n- Also rename the field" in task
    run.close()


def test_split_node_is_idempotent_after_a_partial_queue(tmp_path: Path) -> None:
    session_id = "t-parent-g1-split-plan-0-0"
    first_key = f"split:{session_id}#0"
    port = FakeSubtickets({first_key: "t-existing-0"})
    state = {
        "ticket_id": "t-parent",
        "title": "Big ticket",
        "round": 0,
        "attempts": {},
        "runs": [{"role": "split-plan", "session_id": session_id}],
        "split_output": split_output(),
        "split_children": None,
    }
    updates, _flow = _direct_split_node(port, state)
    assert [call["key"] for call in port.calls] == [
        f"split:{session_id}#0",
        f"split:{session_id}#1",
    ]
    assert len(port.items) == 2
    assert updates["split_children"] == [
        {"id": "t-existing-0", "title": "Part one"},
        {"id": "t-sub-2", "title": "Part two"},
    ]
    assert updates["outcome"] == "split"
    assert updates["ask"] is None and updates["resume_to"] is None

    again, _flow = _direct_split_node(
        port, {**state, "split_children": updates["split_children"]},
    )
    assert len(port.calls) == 2
    assert again["split_children"] == updates["split_children"]
    assert again["outcome"] == "split"


def test_split_node_cuts_the_reason_at_1500_characters(tmp_path: Path) -> None:
    reason = "r" * 1600 + "TAIL"
    port = FakeSubtickets()
    state = {
        "ticket_id": "t-parent",
        "title": "Big",
        "round": 0,
        "attempts": {},
        "runs": [{"role": "split-plan", "session_id": "sess"}],
        "split_output": split_output(reason=reason),
    }
    updates, _flow = _direct_split_node(port, state)
    assert updates["outcome"] == "split"
    details = port.calls[0]["details"]
    assert "TAIL" not in details
    assert details.rsplit("split because:\n", 1)[1] == "r" * 1500


def test_split_node_without_split_output_asks_retry(tmp_path: Path) -> None:
    port = FakeSubtickets()
    updates, flow = _direct_split_node(port, {
        "ticket_id": "t-parent",
        "title": "Big",
        "round": 0,
        "attempts": {},
        "runs": [],
    })
    assert updates["ask"]["kind"] == "retry"
    assert updates["resume_to"] == flow.entry
    assert port.calls == []


@pytest.mark.parametrize(
    ("split", "limits", "needle"),
    [
        ({"reason": "big", "subtickets": []}, {}, "invalid or missing split"),
        (
            {"reason": "big", "subtickets": [
                {"title": "one", "details": "", "acceptance": ["ok"]},
            ]},
            {},
            "invalid or missing split",
        ),
        (
            {"reason": "big", "subtickets": [
                {"title": "one", "details": "details", "acceptance": []},
            ]},
            {},
            "invalid or missing split",
        ),
        (
            split_output(),
            {"subtickets_per_split": 1},
            "over the limit of 1",
        ),
    ],
    ids=["zero-subtickets", "empty-details", "no-acceptance", "over-split-limit"],
)
def test_invalid_split_asks_retry_without_queueing(
    tmp_path: Path, split: dict[str, Any], limits: dict[str, int], needle: str,
) -> None:
    port = FakeSubtickets()
    run = _split_run(tmp_path, port, split=split, **limits)
    run.start()
    question = run.pending()
    assert question is not None
    assert question["kind"] == "retry"
    assert needle in question["question"]
    assert question["context"]["role"] == "split-plan"
    assert run.result() is None
    assert run.values().get("split_output") is None
    assert run.values().get("split_children") is None
    assert port.calls == []
    assert len(requests_for(run.env, "split-plan")) == 1
    run.close()


def test_failed_splitter_asks_retry_without_queueing(tmp_path: Path) -> None:
    port = FakeSubtickets()
    run = _split_run(
        tmp_path,
        port,
        entry=lambda request: rr(
            request, None, text="", status=Status.FAILED, error="splitter crashed",
        ),
    )
    run.start()
    question = run.pending()
    assert question is not None
    assert question["kind"] == "retry"
    assert question["context"]["status"] == "FAILED"
    assert "splitter crashed" in question["question"]
    assert port.calls == []
    run.close()


def test_null_subtickets_port_asks_retry_and_queues_nothing(tmp_path: Path) -> None:
    run = _split_run(tmp_path, NullSubtickets())
    run.start()
    question = run.pending()
    assert question is not None
    assert question["kind"] == "retry"
    assert "subtickets are not configured" in question["question"]
    assert question["context"]["error"] == "subtickets are not configured"
    assert run.values()["resume_to"] == "split-plan"
    assert run.values().get("split_children") is None
    assert run.result() is None
    run.close()


def test_split_node_queues_high_priority_children_in_list_order(tmp_path: Path) -> None:
    queue = TicketQueue(
        tmp_path / "state", 5, 1, subtickets_per_split=4, split_depth=2,
    )
    parent = queue.add("Parent", details="big", repo=str(tmp_path / "repo"), project_id="p")
    port = QueueSubtickets(queue)
    state = {
        "ticket_id": parent.id,
        "title": parent.title,
        "round": 0,
        "attempts": {},
        "runs": [{"role": "split-plan", "session_id": "sess"}],
        "split_output": split_output(),
    }
    updates, _flow = _direct_split_node(port, state)
    assert updates["outcome"] == "split"
    assert [call["title"] for call in port.calls] == ["Part one", "Part two"]
    with queue._connect() as conn:
        rows = conn.execute(
            "SELECT id, title, priority, state, depth, dedupe_key FROM tickets "
            "WHERE parent_id = ? ORDER BY rowid",
            (parent.id,),
        ).fetchall()
    assert [row["title"] for row in rows] == ["Part one", "Part two"]
    assert [row["priority"] for row in rows] == ["high", "high"]
    assert [row["state"] for row in rows] == ["queued", "queued"]
    assert [row["depth"] for row in rows] == [1, 1]
    assert [row["dedupe_key"] for row in rows] == [
        "split:sess#0", "split:sess#1",
    ]
    assert [row["id"] for row in rows] == [
        child["id"] for child in updates["split_children"]
    ]


def _config(tmp_path: Path) -> Any:
    path = tmp_path / "config.toml"
    path.write_text('[sandbox]\nmode = "off"\n', encoding="utf-8")
    return load(path, {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    })


def test_demo_splitter_runs_subdivide_to_split_with_two_high_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_GRAPH_DEMO_DELAY_MS", "0")
    config = _config(tmp_path)
    state = tmp_path / "state"
    queue = TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        split_depth=config.limits.split_depth,
    )
    workspace = FakeWorkspace(tmp_path / "ws")
    worker = Worker(
        config, state, harness="demo", workspace=workspace, queue=queue,
    )
    worker.pipeline = compiled("subdivide")
    config.roles["split-plan"] = config.roles["splitter"]
    worker.app.role_harnesses["split-plan"] = worker.app.role_harnesses["splitter"]
    worker.app.primary_models["split-plan"] = worker.app.primary_models["splitter"]
    worker.app._prompts["split-plan"] = worker.app._prompts["splitter"]

    parent = queue.add(
        "Tarea enorme [split]",
        details="Es un pedido con dos entregables.",
        repo=str(tmp_path / "repo"),
    )
    assert parent.state == "queued"
    with queue._connect(immediate=True) as conn:
        conn.execute(
            "UPDATE tickets SET phase = 'subdivide', depth = 0, result_json = ? WHERE id = ?",
            (json.dumps({"status": "split_requested", "reason": "Es muy grande"}), parent.id),
        )

    assert worker.run("once") == 0
    after = queue.get(parent.id)
    assert after is not None
    assert after.state == "split"
    assert after.result is not None
    assert after.result["status"] == "split"
    assert "dos entregables" in after.result["reason"]
    children = after.result["children"]
    assert [child["title"] for child in children] == [
        "Parte 1: Tarea enorme", "Parte 2: Tarea enorme",
    ]
    with queue._connect() as conn:
        rows = conn.execute(
            "SELECT id, title, priority, state, details FROM tickets "
            "WHERE parent_id = ? ORDER BY rowid",
            (parent.id,),
        ).fetchall()
    assert [row["title"] for row in rows] == [
        "Parte 1: Tarea enorme", "Parte 2: Tarea enorme",
    ]
    assert [row["priority"] for row in rows] == ["high", "high"]
    assert [row["state"] for row in rows] == ["queued", "queued"]
    assert [row["id"] for row in rows] == [child["id"] for child in children]
    assert "Subticket 1 of 2" in rows[0]["details"]
    assert "Subticket 2 of 2" in rows[1]["details"]
    kinds = [event.kind for event in queue.events(parent.id)]
    assert kinds.index("claimed") < kinds.index("split")
    assert "cleanup_error" not in kinds


# --- S5: the lead's split decision and the generation hand-off -------------


def test_parse_output_accepts_a_split_plan_without_a_commit_message() -> None:
    split_plan = {
        "summary": "Too big for one run",
        "split": {"reason": "Two independent deliverables"},
    }
    result = RoleResult(
        status=Status.OK,
        text="split",
        output=split_plan,
        session_id="s",
        usage=Usage(),
        model="fake/model",
    )
    parsed = graph_mod._parse_output(result, Output.PLAN)
    assert parsed is not None
    assert parsed["split"] == {"reason": "Two independent deliverables"}
    normal = RoleResult(
        status=Status.OK,
        text="plan",
        output={"summary": "Plan", "acceptance_criteria": ["ok"], "build_task": "do it"},
        session_id="s",
        usage=result.usage,
        model="fake/model",
    )
    assert graph_mod._parse_output(normal, Output.PLAN) is None


def test_lead_split_plan_requests_split_and_routes_straight_to_finish(tmp_path: Path) -> None:
    env = make_env(tmp_path, limits=_limits())
    run = Run(tmp_path, "default", env=env)
    run.env.harness.script[("lead", 0)] = lambda r: rr(
        r, {"summary": "Split it", "split": {"reason": "Two parts"}}, text="split",
    )
    run.start()
    assert run.result() == ("split_requested", "Two parts")
    assert run.pending() is None
    values = run.values()
    assert values["split_requested"] == {"reason": "Two parts"}
    assert values["plan"]["split"] == {"reason": "Two parts"}
    assert values["result"]["status"] == "split_requested"
    assert values["result"]["reason"] == "Two parts"
    assert [r.role for r in env.harness.requests] == ["lead"]
    assert [d["node"] for k, d in run.records.events if k == "stage"] == [
        "prepare", "plan"
    ]
    run.close()


def test_split_depth_limit_asks_split_depth_and_guidance_replans_without_split(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, limits=_limits())
    run = Run(tmp_path, "default", env=env, state={"depth": 2})
    run.env.harness.script[("lead", 0)] = lambda r: rr(
        r, {"summary": "Split it", "split": {"reason": "Too big"}}, text="split",
    )
    run.env.harness.script[("lead", 1)] = lambda r: rr(r, plan_output(), text="plan")
    run.env.harness.script[("build", 0)] = build_callback(env.ws)
    run.start()
    question = run.pending()
    assert question is not None
    assert question["kind"] == "split_depth"
    assert question["question"] == (
        "The lead wants to split this ticket again, but the split depth limit "
        "(2) is reached. Answer with guidance for the lead to plan it as one "
        "ticket, or 'abandon'."
    )
    assert question["context"] == {"depth": 2, "limit": 2}
    assert run.values()["plan"]["split"] == {"reason": "Too big"}
    assert run.values()["resume_to"] == "plan"
    run.resume("Plan it as one ticket")
    assert run.pending() is None
    assert run.result() is not None and run.result()[0] == "integrated"
    assert run.values().get("split_requested") is None
    second = requests_for(env, "lead")[1]
    assert "User guidance:\n- Plan it as one ticket" in second.task
    assert "split" not in (second.output or {})
    run.close()


def test_split_depth_ask_can_be_abandoned(tmp_path: Path) -> None:
    env = make_env(tmp_path, limits=_limits())
    run = Run(tmp_path, "default", env=env, state={"depth": 2})
    run.env.harness.script[("lead", 0)] = lambda r: rr(
        r, {"summary": "Split it", "split": {"reason": "Too big"}}, text="split",
    )
    run.start()
    question = run.pending()
    assert question is not None and question["kind"] == "split_depth"
    run.resume("abandon")
    assert run.result() == ("failed", "abandoned by user")
    assert run.values().get("split_requested") is None
    assert [r.role for r in env.harness.requests] == ["lead"]
    run.close()


def test_a_change_during_the_subdivide_run_folds_at_the_entry_and_never_lands(
    tmp_path: Path,
) -> None:
    port = FakeSubtickets()
    run = _split_run(tmp_path, port)
    original = run.env.harness.script[("split-plan", 0)]
    added = {"done": False}

    def first(request: Any) -> Any:
        if not added["done"]:
            added["done"] = True
            run.changes_port.add("Also rename the field")
        return original(request)

    run.env.harness.script[("split-plan", 0)] = first
    run.env.harness.script[("split-plan", 1)] = lambda r: rr(
        r, split_output(), text="split",
    )
    run.start()
    assert run.result() == ("split", None)
    assert len(port.calls) == 2
    splitter_requests = requests_for(run.env, "split-plan")
    assert len(splitter_requests) == 2
    assert "Changes requested by the user:\n- Also rename the field" in splitter_requests[1].task
    flow = graph.Flow(compiled("subdivide"))
    assert not ({"commit", "sync", "integrate"} & set(flow.nodes))
    assert run.env.ws._integration_tip is None
    run.close()


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )
    return done.stdout.strip()


def _new_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "web"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# Web\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "user.name=U", "-c", "user.email=u@example.invalid",
         "commit", "-qm", "init")
    return repo


def test_demo_split_flow_end_to_end_with_real_repo_and_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_GRAPH_DEMO_DELAY_MS", "0")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state-xdg"),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "LANG": "C.UTF-8",
    }
    for name in ("home", "config", "run", "state-xdg"):
        (tmp_path / name).mkdir()
    (tmp_path / "run").chmod(0o700)
    path = tmp_path / "config.toml"
    path.write_text('[sandbox]\nmode = "off"\n', encoding="utf-8")
    config = load(path, env)
    state = tmp_path / "state"
    queue = TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        split_depth=config.limits.split_depth,
    )
    docs = DocStore(tmp_path / "config" / "factory-graph", lambda: config)
    projects = ProjectStore(docs, queue)
    repo = _new_repo(tmp_path)
    suggested = projects.probe(repo).suggested.model_dump(mode="json", exclude={"id"})
    suggested.update({"mode": "auto", "checks": ["test -f README.md"]})
    project = projects.add(suggested).doc
    integration = Integration(state, queue=queue)
    ticket = queue.add(
        "Tarea enorme [split]", details="Dos entregables independientes.",
        repo=str(repo), project_id=project.id, start="now",
    )

    def process(ticket_id: str) -> Any:
        current = queue.get(ticket_id)
        assert current is not None
        assignment = assign(current, project, config=config, queue=queue, docs=docs)
        workspace = GitWorkspace(state, project.integration_branch)
        if workspace.prepared(ticket_id) is None:
            integration.follow_target(project)
        app = App(
            assignment.config, state, harness="demo", workspace=workspace,
            queue=queue, env=env, prompts=assignment.prompts,
        )
        app.preflight()
        worker = Worker(assignment.config, state, app=app, queue=queue, env=env)
        worker.pipeline = assignment.pipeline
        claim = queue.claim(ticket_id)
        assert claim is not None
        try:
            with claim:
                worker.process(claim)
        finally:
            app.close()
        return queue.get(ticket_id)

    after_work = process(ticket.id)
    assert after_work is not None
    assert after_work.state == "queued"
    assert after_work.phase == "subdivide"
    assert after_work.generation == 1
    assert after_work.pipeline_hash is None
    assert after_work.result is not None
    assert after_work.result["status"] == "split_requested"
    assert "dos entregables" in after_work.result["reason"]
    kinds = [event.kind for event in queue.events(ticket.id)]
    assert "split_requested" in kinds and "split" not in kinds

    parent = process(ticket.id)
    assert parent is not None
    assert parent.state == "split"
    assert parent.result is not None
    assert parent.result["status"] == "split"
    assert "dos entregables" in parent.result["reason"]
    children = parent.result["children"]
    assert [child["title"] for child in children] == [
        "Parte 1: Tarea enorme", "Parte 2: Tarea enorme",
    ]
    with queue._connect() as conn:
        rows = conn.execute(
            "SELECT id, title, priority, state, depth, phase FROM tickets "
            "WHERE parent_id = ? ORDER BY rowid",
            (ticket.id,),
        ).fetchall()
    assert [row["title"] for row in rows] == [
        "Parte 1: Tarea enorme", "Parte 2: Tarea enorme",
    ]
    assert [row["priority"] for row in rows] == ["high", "high"]
    assert [row["state"] for row in rows] == ["queued", "queued"]
    assert [row["depth"] for row in rows] == [1, 1]
    assert [row["phase"] for row in rows] == ["work", "work"]
    assert [row["id"] for row in rows] == [c["id"] for c in children]
    assert [c["title"] for c in children] == [row["title"] for row in rows]

    first_done = process(children[0]["id"])
    second_done = process(children[1]["id"])
    assert first_done is not None and first_done.state == "done"
    assert second_done is not None and second_done.state == "done"
    assert first_done.result is not None and second_done.result is not None
    first_sha = first_done.result["sha"]
    second_sha = second_done.result["sha"]
    assert first_sha != second_sha
    assert second_done.result["diff"]["base"] == first_sha
    assert _git(repo, "merge-base", "--is-ancestor", first_sha, second_sha) == ""
    assert _git(repo, "show", f"{second_sha}:demo/parte-1-tarea-enorme.md")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_split_parent_change_becomes_a_new_work_ticket_at_the_queue_level(
    tmp_path: Path,
) -> None:
    queue = TicketQueue(tmp_path / "state")
    parent = queue.add(
        "split parent", repo=str(tmp_path / "repo"), project_id="p1", start="now",
    )
    with queue.claim(parent.id) as claim:
        claim.split({
            "status": "split", "reason": "r",
            "children": [{"id": "t-11111111", "title": "Part"}],
        })
    change = queue.add_change(parent.id, "Also update the docs")
    new_id = queue.add_change_ticket(parent.id, change.id, change.text)
    created = queue.get(new_id)
    assert created is not None
    assert created.kind == "work"
    assert created.parent_id == parent.id
    assert created.state == "queued"
    assert created.repo == parent.repo
    assert created.project_id == parent.project_id
    stored = next(c for c in queue.changes(parent.id) if c.id == change.id)
    assert stored.state == "moved"
    assert stored.effect == "new_ticket"
    assert stored.new_ticket_id == new_id
    assert queue.get(parent.id).state == "split"


class Crash(BaseException):
    pass


def _requests(harness: FakeHarness, role: str) -> list[Any]:
    return [request for request in harness.requests if request.role == role]


def _split_plan_callback(request: Any) -> Any:
    return rr(
        request, {"summary": "Split it", "split": {"reason": "Too big"}},
        text="split",
    )


def _make_split_worker(
    config: Any, state: Path, queue: TicketQueue, workspace: FakeWorkspace,
    harness: FakeHarness, *, subdivide: bool = False,
) -> Worker:
    worker = Worker(
        config, state, harness=harness, workspace=workspace, queue=queue,
    )
    if subdivide:
        worker.pipeline = compiled("subdivide")
        worker.config.roles["split-plan"] = worker.config.roles["splitter"]
        worker.app.role_harnesses["split-plan"] = worker.app.role_harnesses["splitter"]
        worker.app.primary_models["split-plan"] = worker.app.primary_models["splitter"]
        worker.app._prompts["split-plan"] = worker.app._prompts["splitter"]
    return worker


def test_crash_between_the_split_decision_and_request_split_replays_the_handoff_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    queue = TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        split_depth=config.limits.split_depth,
    )
    workspace = FakeWorkspace(tmp_path / "ws")
    harness = FakeHarness(script={
        ("lead", 0): _split_plan_callback,
        ("split-plan", 0): lambda r: rr(r, split_output(), text="split"),
    })
    ticket = queue.add(
        "Big ticket", details="Too much for one run", repo=str(tmp_path / "repo"),
        start="now",
    )
    worker = _make_split_worker(config, state, queue, workspace, harness)
    original = Claim.request_split

    def crash(self: Claim, reason: str) -> None:
        raise Crash()

    monkeypatch.setattr(Claim, "request_split", crash)
    claim = queue.claim(ticket.id)
    assert claim is not None
    with pytest.raises(Crash):
        worker._process_claim(claim)
    # The process died: release the file lock without closing the claim.
    if claim._lock_fd is not None:
        os.close(claim._lock_fd)
        claim._lock_fd = None
    claim._finished = True
    stuck = queue.get(ticket.id)
    assert stuck is not None
    assert stuck.state == "running" and stuck.phase == "work"
    assert stuck.generation == 0
    assert not any(e.kind == "split_requested" for e in queue.events(ticket.id))

    monkeypatch.setattr(Claim, "request_split", original)
    reclaim = queue.claim(ticket.id)
    assert reclaim is not None
    worker2 = _make_split_worker(config, state, queue, workspace, harness)
    worker2.process(reclaim)
    after = queue.get(ticket.id)
    assert after is not None
    assert after.state == "queued"
    assert after.phase == "subdivide"
    assert after.generation == 1
    assert after.pipeline_hash is None
    assert len([e for e in queue.events(ticket.id) if e.kind == "split_requested"]) == 1
    assert len(_requests(harness, "lead")) == 1

    subdivide_claim = queue.claim(ticket.id)
    assert subdivide_claim is not None
    assert subdivide_claim.ticket.phase == "subdivide"
    assert subdivide_claim.ticket.generation == 1
    worker3 = _make_split_worker(
        config, state, queue, workspace, harness, subdivide=True,
    )
    worker3.process(subdivide_claim)
    parent = queue.get(ticket.id)
    assert parent is not None and parent.state == "split"
    splitter_requests = _requests(harness, "split-plan")
    assert len(splitter_requests) == 1
    assert splitter_requests[0].session_id.startswith(f"{ticket.id}-g1-split-plan-")
    assert len(_requests(harness, "lead")) == 1
    assert len([e for e in queue.events(ticket.id) if e.kind == "split_requested"]) == 1


def test_crash_after_request_split_starts_the_subdivide_generation_fresh(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    state = tmp_path / "state"
    queue = TicketQueue(
        state,
        config.limits.followups_per_ticket,
        config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        split_depth=config.limits.split_depth,
    )
    workspace = FakeWorkspace(tmp_path / "ws")
    harness = FakeHarness(script={
        ("lead", 0): _split_plan_callback,
        ("split-plan", 0): lambda r: rr(r, split_output(), text="split"),
    })
    ticket = queue.add(
        "Big ticket", details="Too much for one run", repo=str(tmp_path / "repo"),
        start="now",
    )
    worker = _make_split_worker(config, state, queue, workspace, harness)
    work_claim = queue.claim(ticket.id)
    assert work_claim is not None
    worker.process(work_claim)
    queued = queue.get(ticket.id)
    assert queued is not None
    assert queued.state == "queued" and queued.phase == "subdivide"
    assert queued.generation == 1
    assert queued.result == {"status": "split_requested", "reason": "Too big"}
    assert len(_requests(harness, "lead")) == 1

    subdivide_claim = queue.claim(ticket.id)
    assert subdivide_claim is not None
    assert subdivide_claim.ticket.generation == 1
    worker2 = _make_split_worker(
        config, state, queue, workspace, harness, subdivide=True,
    )
    worker2.process(subdivide_claim)
    parent = queue.get(ticket.id)
    assert parent is not None and parent.state == "split"
    splitter_requests = _requests(harness, "split-plan")
    assert len(splitter_requests) == 1
    assert splitter_requests[0].session_id.startswith(f"{ticket.id}-g1-split-plan-")
    assert len(_requests(harness, "lead")) == 1
