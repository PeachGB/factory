from __future__ import annotations

import copy
import json
import stat
from pathlib import Path
from dataclasses import replace
from typing import Any

import pytest

from factory_graph.contracts import (
    OUTPUT_MODELS,
    Access,
    Capabilities,
    ModelRef,
    Output,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
)
from factory_graph.harness.fake import FakeHarness
from factory_graph.harness.fallback import FallbackHarness
from factory_graph.harness.models import (
    ModelUnavailable,
    Reply,
    ToolCall,
)
from factory_graph.harness.native import NativeHarness, ToolOutcome, ToolSpec

REPORT_OUTPUT = {
    "summary": "done",
    "files_changed": ["src/x.py"],
    "checks_run": [],
    "risks": [],
    "follow_ups": [],
}


class Crash(BaseException):
    pass


class StubHarness:
    name = "stub"

    def __init__(self, results: list[Any], *, caps: Capabilities | None = None) -> None:
        self.results = list(results)
        self.requests: list[RoleRequest] = []
        self._caps = caps or Capabilities(
            enforces_access=True, sandboxed=True, resume=True, usage=True,
        )

    def capabilities(self) -> Capabilities:
        return self._caps

    def run(self, request: RoleRequest) -> RoleResult:
        self.requests.append(request)
        item = self.results.pop(0)
        if callable(item):
            return item(request)
        if isinstance(item, BaseException):
            raise item
        return item


def make_request(tmp_path: Path, session_id: str = "s1") -> RoleRequest:
    return RoleRequest(
        ticket_id="t-1",
        role="build",
        instructions="SYSTEM",
        task="DO THE TASK",
        cwd=tmp_path,
        access=Access.WRITE,
        output=Output.REPORT,
        session_id=session_id,
        model=ModelRef("anthropic", "m1"),
        timeout_s=60,
        max_turns=20,
    )


def ok(text: str = "ok", model: str = "m", **kw: Any) -> RoleResult:
    return RoleResult(
        status=Status.OK,
        text=text,
        output=REPORT_OUTPUT,
        session_id=kw.pop("session_id", None),
        model=model,
        usage=kw.pop("usage", Usage()),
        **kw,
    )


def limit(
    reason: str = "limit reached", text: str = "", *, permanent: bool = False,
) -> RoleResult:
    return RoleResult(
        status=Status.LIMIT, text=text, error=reason, permanent=permanent,
    )


def test_turns_does_not_hand_over_to_another_model(tmp_path: Path) -> None:
    p1 = ModelRef("anthropic", "claude-x")
    p2 = ModelRef("opencode-go", "glm-y")
    turns = RoleResult(
        status=Status.TURNS,
        text="partial answer",
        error="max turns exceeded (20)",
        session_id="s1",
    )
    h1 = StubHarness([turns])
    h2 = StubHarness([ok("never used", "glm-y")])
    fallback = FallbackHarness([(p1, h1), (p2, h2)], 2, 600)
    result = fallback.run(make_request(tmp_path))
    assert result.status is Status.TURNS
    assert len(h1.requests) == 1
    assert len(h2.requests) == 0
    assert result.handovers == ()


def test_limit_hands_over_with_new_session_and_takeover_note(tmp_path: Path) -> None:
    p1 = ModelRef("anthropic", "claude-x")
    p2 = ModelRef("opencode-go", "glm-y")
    h1 = StubHarness([limit("usage limit reached", "partial answer")])
    h2 = StubHarness([ok("finished", "glm-y", handovers=("inner",))])
    fallback = FallbackHarness([(p1, h1), (p2, h2)], 2, 600)
    request = make_request(tmp_path)

    result = fallback.run(request)

    assert result.status == Status.OK
    assert result.text == "finished"
    assert result.handovers == (
        "anthropic/claude-x -> opencode-go/glm-y: usage limit reached",
        "inner",
    )
    assert len(h1.requests) == 1
    assert h1.requests[0].model == p1
    assert h1.requests[0].session_id == "s1"
    assert len(h2.requests) == 1
    second = h2.requests[0]
    assert second.model == p2
    assert second.session_id == "s1.h1"
    assert second.instructions == "SYSTEM"
    assert second.access == Access.WRITE
    assert second.output == Output.REPORT
    assert "DO THE TASK" in second.task
    assert "usage limit reached" in second.task
    assert "partial answer" in second.task
    assert "the worktree may hold partial work; check git_diff" in second.task


@pytest.mark.parametrize("status", [Status.FAILED, Status.TIMEOUT])
def test_only_limit_hands_over(tmp_path: Path, status: Status) -> None:
    p1 = ModelRef("anthropic", "claude-x")
    p2 = ModelRef("opencode-go", "glm-y")
    non_limit = RoleResult(status=status, text="last", error="boom")
    h1 = StubHarness([non_limit])
    h2 = StubHarness([ok()])
    fallback = FallbackHarness([(p1, h1), (p2, h2)], 2, 600)
    result = fallback.run(make_request(tmp_path))
    assert result == non_limit
    assert result.handovers == ()
    assert len(h2.requests) == 0


def test_zero_max_handovers_returns_limit(tmp_path: Path) -> None:
    p1 = ModelRef("anthropic", "claude-x")
    p2 = ModelRef("opencode-go", "glm-y")
    h1 = StubHarness([limit("down")])
    h2 = StubHarness([ok()])
    fallback = FallbackHarness([(p1, h1), (p2, h2)], 0, 600)
    result = fallback.run(make_request(tmp_path))
    assert result.status == Status.LIMIT
    assert result.error == "down"
    assert result.handovers == ()
    assert len(h2.requests) == 0


def test_all_exhausted_returns_limit_with_handovers_and_respects_cap(tmp_path: Path) -> None:
    refs = [ModelRef("p1", "m1"), ModelRef("p2", "m2"), ModelRef("p3", "m3")]
    harnesses = [
        StubHarness([limit("first reason")]),
        StubHarness([limit("second reason")]),
        StubHarness([ok()]),
    ]
    chain = list(zip(refs, harnesses))
    fallback = FallbackHarness(chain, 1, 600)
    result = fallback.run(make_request(tmp_path))
    assert result.status == Status.LIMIT
    assert result.error == "second reason"
    assert result.handovers == ("p1/m1 -> p2/m2: first reason",)
    assert len(harnesses[0].requests) == 1
    assert len(harnesses[1].requests) == 1
    assert len(harnesses[2].requests) == 0


def test_provider_cooldown_skips_provider_until_expiry(tmp_path: Path) -> None:
    now = [0.0]
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("down"), ok("back", "m1")])
    h2 = StubHarness([ok("first", "m2"), ok("second", "m2")])
    records = tmp_path / "handovers"
    fallback = FallbackHarness(
        [(p1, h1), (p2, h2)], 2, 600,
        records_dir=records, clock=lambda: now[0],
    )

    first = fallback.run(make_request(tmp_path, "a"))
    assert first.status == Status.OK
    assert first.text == "first"
    assert first.handovers == ("p1/m1 -> p2/m2: down",)
    assert len(h1.requests) == 1
    assert len(h2.requests) == 1
    assert h2.requests[0].session_id == "a.h1"

    now[0] = 100.0
    second = fallback.run(make_request(tmp_path, "b"))
    assert second.status == Status.OK
    assert second.text == "second"
    assert len(h1.requests) == 1
    assert len(h2.requests) == 2
    assert h2.requests[1].model == p2
    assert h2.requests[1].session_id == "b"
    assert h2.requests[1].task == "DO THE TASK"
    assert second.handovers == ("p1/m1 -> p2/m2: cooling down",)
    record = json.loads((records / "b.json").read_text(encoding="utf-8"))
    assert record["chain_index"] == 1
    assert record["handover_count"] == 0
    assert record["session_id"] == "b"
    assert record["task"] == "DO THE TASK"

    now[0] = 601.0
    third = fallback.run(make_request(tmp_path, "c"))
    assert third.status == Status.OK
    assert third.text == "back"
    assert third.handovers == ()
    assert len(h1.requests) == 2
    assert h1.requests[1].session_id == "c"
    assert h1.requests[1].model == p1
    assert len(h2.requests) == 2
    assert not (records / "c.json").exists()


def test_all_providers_cooling_down_returns_limit_without_calls(tmp_path: Path) -> None:
    now = [0.0]
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("down one")])
    h2 = StubHarness([limit("down two")])
    fallback = FallbackHarness(
        [(p1, h1), (p2, h2)], 2, 600, clock=lambda: now[0],
    )
    first = fallback.run(make_request(tmp_path, "a"))
    assert first.status == Status.LIMIT
    assert "p1/m1" in (first.error or "")
    assert "down one" in (first.error or "")
    assert "p2/m2" in (first.error or "")
    assert "down two" in (first.error or "")
    assert first.permanent is False
    assert len(h1.requests) == 1
    assert len(h2.requests) == 1

    now[0] = 10.0
    second = fallback.run(make_request(tmp_path, "b"))
    assert second.status == Status.LIMIT
    assert "cooling down" in (second.error or "")
    assert "p1/m1" in (second.error or "") and "down one" in (second.error or "")
    assert "p2/m2" in (second.error or "") and "down two" in (second.error or "")
    assert second.permanent is False
    assert len(h1.requests) == 1
    assert len(h2.requests) == 1


def test_record_written_before_next_model_and_reused_with_same_task(
    tmp_path: Path,
) -> None:
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    p3 = ModelRef("p3", "m3")
    records = tmp_path / "handovers"
    observed: list[dict[str, Any]] = []

    def p2_run(request: RoleRequest) -> RoleResult:
        record_path = records / "s1.json"
        assert record_path.is_file()
        observed.append(json.loads(record_path.read_text(encoding="utf-8")))
        return ok("finished p2", "m2")

    h1 = StubHarness([limit("p1 exhausted", "last p1 text")])
    h2 = StubHarness([p2_run])
    h3 = StubHarness([ok("never", "m3")])
    secret = "TOP-SECRET-VALUE"

    def redact(text: str) -> str:
        return text.replace(secret, "[REDACTED]")

    fallback = FallbackHarness(
        [(p1, h1), (p2, h2), (p3, h3)], 2, 600,
        records_dir=records, redact=redact,
    )
    request = RoleRequest(
        ticket_id="t-1",
        role="build",
        instructions="SYSTEM",
        task=f"DO THE TASK {secret}",
        cwd=tmp_path,
        access=Access.WRITE,
        output=Output.REPORT,
        session_id="s1",
        model=p1,
        timeout_s=60,
        max_turns=20,
    )
    result = fallback.run(request)
    assert result.status == Status.OK
    assert result.handovers == ("p1/m1 -> p2/m2: p1 exhausted",)
    assert len(observed) == 1
    raw = (records / "s1.json").read_text(encoding="utf-8")
    assert secret not in raw
    assert "[REDACTED]" in raw
    assert stat.S_IMODE((records / "s1.json").stat().st_mode) == 0o600
    record = observed[0]
    assert record["chain_index"] == 1
    assert record["handover_count"] == 1
    assert record["session_id"] == "s1.h1"
    assert "p1 exhausted" in record["task"]
    assert "last p1 text" in record["task"]
    assert "the worktree may hold partial work; check git_diff" in record["task"]
    assert "[REDACTED]" in record["task"]
    assert h2.requests[0].session_id == "s1.h1"
    assert h2.requests[0].task != record["task"]
    assert "TOP-SECRET-VALUE" in h2.requests[0].task

    h1_retry = StubHarness([])
    h2_retry = StubHarness([ok("resumed", "m2")])
    h3_retry = StubHarness([])
    fallback_retry = FallbackHarness(
        [(p1, h1_retry), (p2, h2_retry), (p3, h3_retry)], 2, 600,
        records_dir=records, redact=redact,
    )
    resumed = fallback_retry.run(request)
    assert resumed.status == Status.OK
    assert resumed.text == "resumed"
    assert resumed.handovers == ("p1/m1 -> p2/m2: p1 exhausted",)
    assert len(h1_retry.requests) == 0
    assert len(h2_retry.requests) == 1
    assert h2_retry.requests[0].session_id == "s1.h1"
    assert h2_retry.requests[0].task == record["task"]
    assert len(h3_retry.requests) == 0


def test_all_models_at_limit_deletes_record_and_retries_recovered_primary(
    tmp_path: Path,
) -> None:
    now = [0.0]
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    records = tmp_path / "handovers"
    h1 = StubHarness([limit("one"), ok("recovered", "m1")])
    h2 = StubHarness([limit("two")])
    fallback = FallbackHarness(
        [(p1, h1), (p2, h2)], 2, 600,
        records_dir=records, clock=lambda: now[0],
    )
    first = fallback.run(make_request(tmp_path, "s1"))
    assert first.status == Status.LIMIT
    assert "p1/m1" in (first.error or "") and "one" in (first.error or "")
    assert "p2/m2" in (first.error or "") and "two" in (first.error or "")
    assert first.handovers == ("p1/m1 -> p2/m2: one",)
    assert len(h1.requests) == 1
    assert len(h2.requests) == 1
    assert not (records / "s1.json").exists()

    now[0] = 100.0
    second = fallback.run(make_request(tmp_path, "s1"))
    assert second.status == Status.LIMIT
    assert "cooling down" in (second.error or "")
    assert len(h1.requests) == 1
    assert len(h2.requests) == 1
    assert not (records / "s1.json").exists()

    now[0] = 601.0
    third = fallback.run(make_request(tmp_path, "s1"))
    assert third.status == Status.OK
    assert third.text == "recovered"
    assert len(h1.requests) == 2
    assert h1.requests[1].session_id == "s1"
    assert len(h2.requests) == 1


class MiniClient:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: ModelRef,
        max_tokens: int,
        session_id: str,
        timeout_s: float,
    ) -> Reply:
        self.calls.append({
            "system": system,
            "messages": copy.deepcopy(messages),
            "model": model,
            "max_tokens": max_tokens,
            "session_id": session_id,
        })
        item = self.replies.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item


class MiniBox:
    def __init__(self, read_calls: list[int]) -> None:
        self.read_calls = read_calls

    def specs(self, access: Access, output: Output) -> list[ToolSpec]:
        return [
            ToolSpec("read_file", "Read", {"type": "object"}),
            ToolSpec("submit_report", "Finish", {"type": "object"}, finishing=True),
        ]

    def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "read_file":
            self.read_calls[0] += 1
            raise Crash()
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)


def _tool_reply(call_id: str, name: str, args: dict[str, Any], text: str = "") -> Reply:
    return Reply(
        raw={"role": "assistant", "content": [{
            "type": "tool_use", "id": call_id, "name": name, "input": args,
        }]},
        text=text,
        tool_calls=[ToolCall(call_id, name, args)],
        stop="tool_use",
        usage=Usage(),
    )


def test_rerun_after_crash_continues_last_handover_session(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    p1 = ModelRef("anthropic", "m1")
    p2 = ModelRef("opencode-go", "m2")
    read_calls = [0]

    c1 = MiniClient([ModelUnavailable("first provider limited")])
    n1 = NativeHarness(
        lambda ref: c1, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    c2 = MiniClient([
        _tool_reply("r1", "read_file", {"path": "a"}, text="p2 partial"),
        _tool_reply("r2", "submit_report", {"summary": "late"}),
    ])
    n2 = NativeHarness(
        lambda ref: c2, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    records = tmp_path / "handovers"
    fallback = FallbackHarness(
        [(p1, n1), (p2, n2)], 2, 600, records_dir=records,
    )

    with pytest.raises(Crash):
        fallback.run(make_request(tmp_path, "s1"))
    assert len(c1.calls) == 1
    assert len(c2.calls) == 1
    assert c2.calls[0]["session_id"] == "s1.h1"
    assert read_calls == [1]
    assert (sessions_dir / "s1.json").is_file()
    assert (sessions_dir / "s1.h1.json").is_file()

    c1_retry = MiniClient([])
    n1_retry = NativeHarness(
        lambda ref: c1_retry, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    c2_retry = MiniClient([
        _tool_reply("r3", "submit_report", {"summary": "done"}),
    ])
    n2_retry = NativeHarness(
        lambda ref: c2_retry, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    fallback_retry = FallbackHarness(
        [(p1, n1_retry), (p2, n2_retry)], 2, 600, records_dir=records,
    )
    result = fallback_retry.run(make_request(tmp_path, "s1"))
    assert result.status == Status.OK
    assert result.output == REPORT_OUTPUT
    assert result.session_id == "s1.h1"
    assert c1_retry.calls == []
    assert read_calls == [1]
    assert len(c2_retry.calls) == 1
    assert c2_retry.calls[0]["session_id"] == "s1.h1"
    messages = c2_retry.calls[0]["messages"]
    assert len(messages) >= 3
    assert messages[0]["kind"] == "user"
    assert "the worktree may hold partial work; check git_diff" in messages[0]["text"]
    tool_results = [msg for msg in messages if msg.get("kind") == "tool_results"]
    assert tool_results
    assert tool_results[-1]["results"] == [{
        "id": "r1",
        "text": "interrupted: outcome unknown, inspect the state",
        "is_error": True,
    }]

    c1_final = MiniClient([])
    n1_final = NativeHarness(
        lambda ref: c1_final, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    c2_final = MiniClient([])
    n2_final = NativeHarness(
        lambda ref: c2_final, lambda req: MiniBox(read_calls),
        sessions_dir, lambda text: text,
    )
    fallback_final = FallbackHarness(
        [(p1, n1_final), (p2, n2_final)], 2, 600, records_dir=records,
    )
    stored = fallback_final.run(make_request(tmp_path, "s1"))
    assert stored.status == Status.OK
    assert stored.output == REPORT_OUTPUT
    assert c1_final.calls == []
    assert c2_final.calls == []
    assert read_calls == [1]


@pytest.mark.parametrize(
    ("role", "output"),
    [
        ("lead", Output.PLAN),
        ("architect", Output.REPORT),
        ("review", Output.VERDICT),
        ("build", Output.REPORT),
    ],
)
def test_fake_default_script_succeeds_for_every_output(
    tmp_path: Path, role: str, output: Output,
) -> None:
    harness = FakeHarness()
    request = RoleRequest(
        ticket_id="t-1",
        role=role,
        instructions="SYSTEM",
        task="TASK",
        cwd=tmp_path,
        access=Access.WRITE if role == "build" else Access.READ,
        output=output,
        session_id=f"s-{role}",
        model=ModelRef("opencode-go", "m1"),
    )
    result = harness.run(request)
    assert result.status == Status.OK
    assert result.session_id == f"s-{role}"
    assert result.model == "m1"
    assert result.output is not None
    validated = OUTPUT_MODELS[output].model_validate(result.output)
    assert isinstance(result.text, str) and result.text
    assert harness.requests == [request]
    assert harness.capabilities().resume is True


def test_fake_script_maps_role_and_nth_call(tmp_path: Path) -> None:
    first = RoleResult(status=Status.OK, text="first", session_id="s1")
    second = RoleResult(status=Status.TIMEOUT, text="second", session_id="s2")

    def dynamic(request: RoleRequest) -> RoleResult:
        return RoleResult(
            status=Status.OK,
            text=f"dynamic {request.session_id}",
            session_id=request.session_id,
        )

    harness = FakeHarness({
        ("build", 0): first,
        ("build", 1): dynamic,
        ("build", 2): second,
    })
    build_request = RoleRequest(
        ticket_id="t-1", role="build", instructions="S", task="T",
        cwd=tmp_path, access=Access.WRITE, output=Output.REPORT,
        session_id="s1", model=ModelRef("p", "m"),
    )
    assert harness.run(build_request) == first
    result2 = harness.run(
        RoleRequest(
            ticket_id="t-1", role="build", instructions="S", task="T",
            cwd=tmp_path, access=Access.WRITE, output=Output.REPORT,
            session_id="s2", model=ModelRef("p", "m"),
        )
    )
    assert result2.text == "dynamic s2"
    assert harness.run(build_request) == second

    product_request = RoleRequest(
        ticket_id="t-1", role="product", instructions="S", task="T",
        cwd=tmp_path, access=Access.READ, output=Output.REPORT,
        session_id="s3", model=ModelRef("p", "m"),
    )
    product = harness.run(product_request)
    assert product.status == Status.OK
    assert product.output is not None
    OUTPUT_MODELS[Output.REPORT].model_validate(product.output)
    assert [request.session_id for request in harness.requests] == [
        "s1", "s2", "s1", "s3",
    ]
    assert all(request.model.model == "m" for request in harness.requests)


def test_all_chain_unavailable_lists_every_model_and_permanence(
    tmp_path: Path,
) -> None:
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("missing key", permanent=True)])
    h2 = StubHarness([limit("busy", permanent=False)])
    result = FallbackHarness([(p1, h1), (p2, h2)], 2, 600).run(
        make_request(tmp_path, "s1"),
    )
    assert result.status == Status.LIMIT
    assert "p1/m1" in (result.error or "") and "missing key" in (result.error or "")
    assert "p2/m2" in (result.error or "") and "busy" in (result.error or "")
    assert result.permanent is False

    h3 = StubHarness([limit("missing key", permanent=True)])
    h4 = StubHarness([limit("bad model", permanent=True)])
    both = FallbackHarness([(p1, h3), (p2, h4)], 2, 600).run(
        make_request(tmp_path, "s2"),
    )
    assert both.status == Status.LIMIT
    assert both.permanent is True
    assert "missing key" in (both.error or "")
    assert "bad model" in (both.error or "")


def test_shared_temporary_cooldown_remembers_reason(tmp_path: Path) -> None:
    now = [0.0]
    shared: dict[str, float] = {}
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("temporary outage", permanent=False)])
    first = FallbackHarness(
        [(p1, h1)], 2, 600, down_until=shared, clock=lambda: now[0],
    )
    result = first.run(make_request(tmp_path, "a"))
    assert result.status == Status.LIMIT
    assert result.permanent is False
    assert shared["p1"] == 600.0

    now[0] = 10.0
    h1_other = StubHarness([])
    h2_other = StubHarness([limit("another outage", permanent=False)])
    second = FallbackHarness(
        [(p1, h1_other), (p2, h2_other)], 2, 600,
        down_until=shared, clock=lambda: now[0],
    )
    result2 = second.run(make_request(tmp_path, "b"))
    assert result2.status == Status.LIMIT
    assert len(h1_other.requests) == 0
    assert "p1/m1" in (result2.error or "")
    assert "temporary outage" in (result2.error or "")
    assert "p2/m2" in (result2.error or "")
    assert "another outage" in (result2.error or "")
    assert result2.permanent is False

    now[0] = 20.0
    h1_cool = StubHarness([])
    h2_cool = StubHarness([])
    third = FallbackHarness(
        [(p1, h1_cool), (p2, h2_cool)], 2, 600,
        down_until=shared, clock=lambda: now[0],
    )
    result3 = third.run(make_request(tmp_path, "c"))
    assert result3.status == Status.LIMIT
    assert h1_cool.requests == []
    assert h2_cool.requests == []
    assert "temporary outage" in (result3.error or "")
    assert "another outage" in (result3.error or "")
    assert result3.permanent is False


def test_permanent_failures_are_not_stored_in_shared_cooldown(
    tmp_path: Path,
) -> None:
    now = [0.0]
    shared: dict[str, float] = {}
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("no key", permanent=True)])
    result = FallbackHarness(
        [(p1, h1)], 0, 600, down_until=shared, clock=lambda: now[0],
    ).run(make_request(tmp_path, "a"))
    assert result.status == Status.LIMIT
    assert result.permanent is True
    assert shared == {}

    h2 = StubHarness([limit("bad model", permanent=True)])
    result2 = FallbackHarness(
        [(p2, h2)], 0, 600, down_until=shared, clock=lambda: now[0],
    ).run(make_request(tmp_path, "a2"))
    assert result2.status == Status.LIMIT
    assert result2.permanent is True
    assert shared == {}

    now[0] = 10.0
    h1_again = StubHarness([ok("recovered", "m1")])
    h1_other = StubHarness([])
    result3 = FallbackHarness(
        [(p1, h1_again), (p2, h1_other)], 2, 600,
        down_until=shared, clock=lambda: now[0],
    ).run(make_request(tmp_path, "b"))
    assert result3.status == Status.OK
    assert result3.text == "recovered"
    assert len(h1_again.requests) == 1
    assert h1_other.requests == []


def test_permanent_model_failure_hands_over_to_same_provider_next_model(
    tmp_path: Path,
) -> None:
    shared: dict[str, float] = {}
    qwen = ModelRef("opencode-go", "qwen3.7-plus")
    glm = ModelRef("opencode-go", "glm-5.3")
    h_qwen = StubHarness([
        limit("HTTP 404: model not available on this endpoint", permanent=True),
    ])
    h_glm = StubHarness([ok("glm finished", "glm-5.3")])
    fallback = FallbackHarness(
        [(qwen, h_qwen), (glm, h_glm)], 2, 600,
        down_until=shared, clock=lambda: 100.0,
    )
    result = fallback.run(make_request(tmp_path, "s1"))
    assert result.status == Status.OK
    assert result.text == "glm finished"
    assert result.model == "glm-5.3"
    assert len(h_qwen.requests) == 1
    assert len(h_glm.requests) == 1
    assert h_glm.requests[0].model == glm
    assert result.handovers == (
        "opencode-go/qwen3.7-plus -> opencode-go/glm-5.3: "
        "HTTP 404: model not available on this endpoint",
    )
    assert shared == {}


def test_permanent_failure_does_not_hide_fixed_login_in_same_worker(
    tmp_path: Path,
) -> None:
    shared: dict[str, float] = {}
    p1 = ModelRef("claude-code", "opus")
    h1 = StubHarness([
        limit("not signed in with a Claude subscription", permanent=True),
        ok("finished after login", "opus"),
    ])
    first = FallbackHarness(
        [(p1, h1)], 2, 600, down_until=shared, clock=lambda: 100.0,
    )
    result = first.run(make_request(tmp_path, "a"))
    assert result.status == Status.LIMIT
    assert result.permanent is True
    assert shared == {}
    second = FallbackHarness(
        [(p1, h1)], 2, 600, down_until=shared, clock=lambda: 100.0,
    ).run(make_request(tmp_path, "b"))
    assert second.status == Status.OK
    assert second.text == "finished after login"
    assert len(h1.requests) == 2


def test_long_provider_reason_is_capped_before_handover(tmp_path: Path) -> None:
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    h1 = StubHarness([limit("x" * 1000, permanent=False)])
    h2 = StubHarness([ok("done", "m2")])
    result = FallbackHarness([(p1, h1), (p2, h2)], 2, 600).run(
        make_request(tmp_path, "s1"),
    )
    assert result.status == Status.OK
    assert "x" * 501 not in h2.requests[0].task
    assert "x" * 500 not in h2.requests[0].task


def test_harness_exception_includes_redacted_message_without_host_paths(
    tmp_path: Path,
) -> None:
    leaked_path = str(tmp_path / "state" / "sessions" / "leak.json")
    secret = "TOP-SECRET-MARKER"

    class BoomHarness(StubHarness):
        def run(self, request: RoleRequest) -> RoleResult:
            raise RuntimeError(f"failed at {leaked_path} with {secret}")

    def redact(text: str) -> str:
        return text.replace(secret, "[REDACTED]")

    fallback = FallbackHarness(
        [(ModelRef("p1", "m1"), BoomHarness([]))], 2, 600, redact=redact,
    )
    result = fallback.run(make_request(tmp_path, "s1"))
    assert result.status == Status.FAILED
    assert result.error is not None
    assert "RuntimeError" in result.error
    assert "failed at" in result.error
    assert "[REDACTED]" in result.error
    assert secret not in result.error
    assert leaked_path not in result.error
    assert str(tmp_path) not in result.error


def test_deadline_passed_model_unavailable_is_timeout_not_cooldown(
    tmp_path: Path,
) -> None:
    now = [0.0]
    p1 = ModelRef("p1", "m1")
    p2 = ModelRef("p2", "m2")
    shared: dict[str, float] = {}

    class DeadlineClient(MiniClient):
        def complete(self, *args: Any, **kwargs: Any) -> Reply:
            now[0] = 61.0
            raise ModelUnavailable("p1: request timed out")

    native = NativeHarness(
        lambda ref: DeadlineClient([]),
        lambda req: MiniBox([0]),
        tmp_path / "sessions",
        lambda text: text,
        clock=lambda: now[0],
    )
    h2 = StubHarness([ok("other model", "m2")])
    fallback = FallbackHarness(
        [(p1, native), (p2, h2)], 2, 600,
        down_until=shared, clock=lambda: now[0],
    )
    request = replace(make_request(tmp_path, "deadline"), timeout_s=60)
    result = fallback.run(request)
    assert result.status == Status.TIMEOUT
    assert "wall clock" in (result.error or "")
    assert shared == {}
    assert len(h2.requests) == 0


def _hanging_chain(tmp_path: Path, now: list[float]) -> tuple[FallbackHarness, MiniClient]:
    """A first provider that uses up all the time it gets and says nothing."""
    class Hung(MiniClient):
        def complete(self, *args: Any, **kwargs: Any) -> Reply:
            limit = kwargs.get("timeout_s", args[-1] if args else None)
            now[0] += limit
            raise ModelUnavailable(f"p1: request timed out after {limit}s")

    second = MiniClient([_tool_reply("r1", "submit_report", {"summary": "done"})])
    chain = [
        (ref, NativeHarness(
            lambda _ref, client=client: client, lambda req: MiniBox([0]), tmp_path / "sessions",
            lambda text: text, clock=lambda: now[0], request_timeout_s=30,
        ))
        for ref, client in ((ModelRef("p1", "m1"), Hung([])), (ModelRef("p2", "m2"), second))
    ]
    return FallbackHarness(chain, 2, 600, records_dir=tmp_path / "handovers", clock=lambda: now[0]), second


def test_a_request_without_an_answer_moves_on_to_the_next_model(tmp_path: Path) -> None:
    now = [0.0]
    fallback, second = _hanging_chain(tmp_path, now)
    result = fallback.run(make_request(tmp_path))          # 60 s for the role, 30 s for one request
    assert result.status == Status.OK
    assert now[0] == 30.0
    assert len(second.calls) == 1
    assert "timed out after 30s" in result.handovers[0]


def test_a_request_that_uses_up_the_time_of_the_role_is_still_a_timeout(tmp_path: Path) -> None:
    now = [0.0]
    fallback, second = _hanging_chain(tmp_path, now)
    result = fallback.run(replace(make_request(tmp_path), timeout_s=20))
    assert result.status == Status.TIMEOUT
    assert second.calls == [] and result.handovers == ()
