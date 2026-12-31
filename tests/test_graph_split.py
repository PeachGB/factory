from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

import factory_graph.graph as graph_mod
from factory_graph import graph
from factory_graph.config import load
from factory_graph.contracts import NullSubtickets, Output, Status
from factory_graph.fake_workspace import FakeWorkspace
from factory_graph.graph import outcome
from factory_graph.queue import TicketQueue
from factory_graph.worker import Worker
from test_engine import Run, compiled
from test_graph import make_env, requests_for, rr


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
