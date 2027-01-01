"""An agent that seems stuck: when it is looked at, and what comes of it."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from factory_graph import proc
from factory_graph.contracts import (
    Access,
    Advice,
    CommandResult,
    DiffResult,
    HarnessDeps,
    ModelRef,
    Output,
    RoleRequest,
)
from factory_graph.harness.tools import create_toolbox
from factory_graph.watch import MAX_LOOKS, MAX_OUTPUT_CHARS, Watch

DNS = b"[WARN] GET https://registry.npmjs.org/x: Temporary failure in name resolution. Will retry in 1m.\n"


def _request(cwd: Path, *, access: Access = Access.WRITE, session: str = "t-00000001-g0-build-1-0") -> RoleRequest:
    return RoleRequest(
        ticket_id="t-00000001", role="build", instructions="i", task="THE TASK", cwd=cwd, access=access,
        output=Output.REPORT, session_id=session, model=ModelRef("p", "m"), timeout_s=60,
    )


class World:
    def __init__(self, *answers: Any, after_s: float = 0.05, offline: bool = False) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str]] = []
        self.dropped: list[str] = []
        self.watch = Watch(
            after_s=after_s, ask=self._ask, drop=self.dropped.append, offline=lambda request: offline,
            changes=lambda request: "src/a.py", redact=lambda text: text.replace("SECRET", "[REDACTED]"),
            every_s=0.01,
        )

    def _ask(self, request: RoleRequest, session: str, task: str) -> Advice | None:
        self.asked.append((session, task))
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer()
        return answer


def _run(code: str, timeout_s: float = 20):
    """A real process, so that ending it is real too."""
    def run(tap) -> CommandResult:
        result = proc.run(
            [sys.executable, "-c", code], env={}, timeout_s=timeout_s, merge_stderr=True, on_stdout=tap,
        )
        return CommandResult(result.exit_code, result.stdout.decode(), result.timed_out)
    return run


def _advice(decision: str, **more: Any) -> Advice:
    return Advice(decision=decision, summary=f"because {decision}", **more)     # type: ignore[arg-type]


SLEEP = "import time; print('waiting SECRET', flush=True); time.sleep(20)"


@pytest.mark.parametrize("decision", ["cut", "ask"])
def test_a_command_that_cannot_end_is_ended(tmp_path: Path, decision: str) -> None:
    world = World(_advice(decision))
    world.watch.after_s = 0.5           # so that the output is there
    started = time.monotonic()
    result, advice = world.watch.command(_request(tmp_path), "make  dev", ["edited a"], _run(SLEEP))
    assert time.monotonic() - started < 10
    assert advice is not None and advice.decision == decision
    assert result.exit_code not in (0, None)
    session, task = world.asked[0]
    assert session.startswith("t-00000001-g0-build-1-0-look-")
    for part in ("make  dev", "waiting [REDACTED]", "- edited a", "src/a.py", "THE TASK"):
        assert part in task
    assert "SECRET" not in task


@pytest.mark.parametrize("answer", [_advice("wait"), None, lambda: 1 / 0])
def test_a_command_goes_on_when_told_to_wait_or_without_a_useful_answer(tmp_path: Path, answer: Any) -> None:
    world = World(answer)
    result, advice = world.watch.command(
        _request(tmp_path), "make test", [], _run("import time; time.sleep(0.6); print('ok')"),
    )
    assert (result.exit_code, result.output, advice) == (0, "ok\n", None)
    assert len(world.asked) == 1 and world.dropped == []


def test_a_quick_command_is_not_looked_at(tmp_path: Path) -> None:
    world = World(after_s=30)
    result, advice = world.watch.command(_request(tmp_path), "true", [], _run("print('ok')"))
    assert (result.exit_code, advice, world.asked) == (0, None, [])


def test_an_answer_that_comes_after_the_end_never_touches_the_next_command(tmp_path: Path) -> None:
    release, answered = threading.Event(), threading.Event()

    def late() -> Advice:
        release.wait(10)
        answered.set()
        return _advice("cut")

    world = World(late)
    request = _request(tmp_path)
    result, advice = world.watch.command(request, "one", [], _run("import time; time.sleep(0.4)"))
    assert (result.exit_code, advice) == (0, None)
    assert world.dropped == [world.asked[0][0]]
    world.watch.after_s = 30

    def next_command(tap) -> CommandResult:
        release.set()
        assert answered.wait(5)
        return _run("import time; time.sleep(0.3); print('whole')")(tap)

    result, advice = world.watch.command(request, "two", [], next_command)
    assert (result.exit_code, result.output, advice) == (0, "whole\n", None)


def test_a_run_is_looked_at_twice_at_most_and_once_for_each_cause(tmp_path: Path) -> None:
    world = World(*[_advice("wait")] * 5)
    slow = _run("import time; time.sleep(0.3)")
    request = _request(tmp_path)
    taken_over = _request(tmp_path, session=request.session_id + ".h1")
    world.watch.command(request, "make test", [], slow)
    world.watch.command(taken_over, "make  test", [], slow)     # the same one
    assert len(world.asked) == 1
    world.watch.command(request, "make lint", [], slow)
    world.watch.command(request, "make docs", [], slow)
    assert len(world.asked) == MAX_LOOKS
    assert world.watch.idle(request, "") is None
    world.watch.command(_request(tmp_path, session="t-00000001-g0-build-2-1"), "make test", [], slow)
    assert len(world.asked) == MAX_LOOKS + 1
    assert len({session for session, _ in world.asked}) == MAX_LOOKS + 1


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(("offline", "at", "ended"), [
    (True, (0, 10, 70), True),              # what pnpm does
    (True, (0,), False),                    # it failed once and the command went on
    (False, (0, 10, 70), False),            # with network they may still work
])
def test_retries_without_network_are_ended_without_asking_an_agent(
    tmp_path: Path, offline: bool, at: tuple[int, ...], ended: bool,
) -> None:
    world, clock = World(after_s=10_000, offline=offline), Clock()
    world.watch._clock = clock

    def run(tap) -> CommandResult:
        for second in at:
            clock.now = second
            tap(DNS)
        clock.now = 200
        tap(b"....... [ 40%]\n")
        return _run("import time; time.sleep(20)" if ended else "import time; time.sleep(0.2)")(tap)

    result, advice = world.watch.command(_request(tmp_path), "pnpm test", [], run)
    assert world.asked == []
    if ended:
        assert advice is not None and advice.decision == "cut" and "no network" in advice.summary
    else:
        assert (result.exit_code, advice) == (0, None)


def test_the_output_shown_to_the_agent_is_the_end_and_never_half_a_key(tmp_path: Path) -> None:
    world = World(_advice("cut"))
    world.watch.after_s = 0.5
    code = "import time; print('x' * 20000 + 'SECRET', flush=True); print('last', flush=True); time.sleep(20)"
    world.watch.command(_request(tmp_path), "c", [], _run(code))
    shown = world.asked[0][1]
    assert "last" in shown and "SECRET" not in shown and "xxxx" not in shown
    assert len(shown) < MAX_OUTPUT_CHARS + 2_000


def test_nothing_is_watched_when_it_is_off(tmp_path: Path) -> None:
    world = World(after_s=0)
    seen: list[Any] = []
    world.watch.command(_request(tmp_path), "c", [], lambda tap: seen.append(tap) or CommandResult(0, ""))
    assert seen == [None]
    assert world.watch.idle(_request(tmp_path), "") is None


# --- what the tools make of it --------------------------------------------------

class Checks:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def run(self, command, cwd, access, timeout_s, **more) -> CommandResult:
        self.calls.append((command, access, timeout_s, more))
        return CommandResult(-9, "partial")


class FixedWatch:
    def __init__(self, advice: Advice | None) -> None:
        self.advice, self.recent = advice, []

    def command(self, request, command, recent, run):
        self.recent.append(recent)
        return run(None), self.advice

    def idle(self, request, done):
        return self.advice


def _deps(tmp_path: Path, watch: Any, checks: Checks) -> HarnessDeps:
    return HarnessDeps(
        state_dir=tmp_path, secret=lambda name: None, redact=lambda text: text.replace("SECRET", "[REDACTED]"),
        diff=lambda cwd, path: DiffResult((), ""), checks=checks, watch=watch,
    )


@pytest.mark.parametrize("decision", ["cut", "ask"])
def test_the_agent_reads_why_its_command_was_stopped(tmp_path: Path, decision: str) -> None:
    watch = FixedWatch(Advice(decision=decision, summary="No network SECRET", guidance="Run only tests/a"))
    box = create_toolbox(_request(tmp_path), _deps(tmp_path, watch, Checks()))
    box.call("write_file", {"path": "a", "content": "x"})
    outcome = box.call("run_command", {"command": "pnpm test"})
    assert outcome.is_error
    assert "stopped this command before it ended. No network [REDACTED]" in outcome.text
    assert "What to do now: Run only tests/a" in outcome.text and "partial" in outcome.text
    assert outcome.note == "ran command (stopped by the factory): pnpm test"
    assert outcome.stop == ("No network [REDACTED]" if decision == "ask" else None)
    assert watch.recent == [("wrote 1 chars to a",)]


def test_commands_of_a_role_that_cannot_write_are_not_watched(tmp_path: Path) -> None:
    checks = Checks()
    box = create_toolbox(_request(tmp_path, access=Access.VERIFY), _deps(tmp_path, FixedWatch(_advice("ask")), checks))
    assert box.call("run_command", {"command": "make test"}).stop is None
    assert checks.calls == [("make test", Access.VERIFY, 60, {})]
