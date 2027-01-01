"""An agent that writes code can send a ticket that is too big back to the lead, before it writes anything."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from factory_graph.contracts import RoleResult, Status, Usage
from factory_graph.harness.fake import _default_result

from test_rescue import World, repo  # noqa: F401

TOO_BIG = {"why": "Three screens and a migration.", "parts": ["The migration", "The screens"]}


def _world(tmp_path: Path, repo: Path, *, says: int, splits: bool = False, writes: bool = False) -> World:  # noqa: F811
    """`says`: how many build rounds say that the ticket is too big. `splits`: what the lead does the second time."""
    world = World(tmp_path, repo, ["true"], mode="off")   # not about the sandbox: runs where bwrap cannot nest
    left = [says]

    def run(request: Any) -> RoleResult:
        world.asked.append(request)
        output = {"what": "w", "why": "y"} if request.output.value == "diagnosis" else dict(_default_result(request).output)
        if request.output.value == "plan" and splits and "too big" in request.task:
            output = {"summary": "s", "split": {"reason": "It is right."}}
        if request.role == "build":
            world.built += 1
            big = left[0] > 0
            left[0] -= 1
            if big:
                output["too_big"] = TOO_BIG
            if writes or not big:
                (Path(request.cwd) / "new.txt").write_text("x\n")
        return RoleResult(Status.OK, "", output, request.session_id, Usage(), "m")
    world.fake.run = run                                    # type: ignore[method-assign]
    return world


def _tasks(world: World, role: str) -> list[str]:
    return [r.task for r in world.asked if r.role == role and r.output.value in ("plan", "report")]


def test_the_lead_gets_the_reasons_and_splits(tmp_path, repo) -> None:  # noqa: F811
    world = _world(tmp_path, repo, says=1, splits=True)
    ended = world.go()
    assert ended["state"]["split_requested"] == {"reason": "It is right."} and world.built == 1
    first, second = _tasks(world, "lead")
    assert "too big" not in first
    assert "Three screens and a migration." in second and "- The migration\n- The screens" in second
    assert "User guidance" not in second                    # an agent said it, not the user


def test_the_lead_can_say_no_once_and_for_all(tmp_path, repo) -> None:  # noqa: F811
    world = _world(tmp_path, repo, says=1)
    ended = world.go()
    assert ended["outcome"][0] == "integrated" and world.built == 2
    assert ended["state"]["round"] == 1                     # nothing was built the first time
    assert "do not set `too_big` again" in _tasks(world, "build")[-1]
    assert len({r.session_id for r in world.asked}) == len(world.asked)


def test_a_builder_that_insists_stops_like_any_round_without_changes(tmp_path, repo) -> None:  # noqa: F811
    world = _world(tmp_path, repo, says=9)
    assert world.go()["kind"] == "no_changes"
    assert len(_tasks(world, "lead")) == 2 and world.built == 2


def test_written_work_is_never_left_behind(tmp_path, repo) -> None:  # noqa: F811
    world = _world(tmp_path, repo, says=1, splits=True, writes=True)
    assert world.go()["outcome"][0] == "integrated"
    assert len(_tasks(world, "lead")) == 1


@pytest.mark.parametrize("limit", [0, 1])
def test_at_the_last_depth_the_lead_is_told_to_plan_it_as_one(tmp_path, repo, monkeypatch, limit) -> None:  # noqa: F811
    from dataclasses import replace

    from factory_graph import config
    real = config.defaults()
    monkeypatch.setattr(config, "defaults", lambda: replace(real, limits=replace(real.limits, split_depth=limit)))
    world = _world(tmp_path, repo, says=1)
    assert world.go()["outcome"][0] == "integrated"
    assert ("cannot be split any further" in _tasks(world, "lead")[-1]) is (limit == 0)
