from __future__ import annotations

import copy
import json
import os
import stat
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from factory_graph.contracts import (
    Access,
    Checks,
    DiffResult,
    HarnessDeps,
    ModelRef,
    Output,
    RoleRequest,
    Status,
    Usage,
)
from factory_graph.harness.models import (
    ContextTooLong,
    ModelRejected,
    ModelUnavailable,
    Reply,
    ToolCall,
)
from factory_graph.harness.native import (
    NativeHarness,
    ToolOutcome,
    ToolSpec,
    create,
)

REPORT_OUTPUT = {
    "summary": "done",
    "files_changed": ["src/x.py"],
    "checks_run": ["make test"],
    "risks": [],
    "follow_ups": [],
}


class Crash(BaseException):
    """Simulates the process dying between side effect and session write."""


@dataclass
class RecordedCall:
    model: ModelRef
    system: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    max_tokens: int
    session_id: str
    timeout_s: float


class ScriptedClients:
    def __init__(self, scripts: dict[str, list[Any]] | None = None) -> None:
        self.scripts: dict[str, list[Any]] = {
            key: list(value) for key, value in (scripts or {}).items()
        }
        self.calls: list[RecordedCall] = []
        self._clients: dict[str, _ScriptedClient] = {}

    def client_for(self, model: ModelRef):
        if model.model not in self._clients:
            self._clients[model.model] = _ScriptedClient(self, model)
        return self._clients[model.model]

    def push(self, model: str, *items: Any) -> None:
        self.scripts.setdefault(model, []).extend(items)


class _ScriptedClient:
    def __init__(self, parent: ScriptedClients, ref: ModelRef) -> None:
        self.parent = parent
        self.ref = ref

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
        self.parent.calls.append(RecordedCall(
            model=model,
            system=system,
            messages=copy.deepcopy(messages),
            tools=copy.deepcopy(tools),
            max_tokens=max_tokens,
            session_id=session_id,
            timeout_s=timeout_s,
        ))
        items = self.parent.scripts.get(self.ref.model)
        if not items:
            raise AssertionError(f"no scripted reply left for {self.ref.model}")
        item = items.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item


class FakeBox:
    def __init__(self, call_fn=None) -> None:
        self.specs_list = [
            ToolSpec("read_file", "Read a file", {"type": "object"}),
            ToolSpec(
                "submit_report", "Finish the report", {"type": "object"},
                finishing=True,
            ),
        ]
        self.call_log: list[tuple[str, dict[str, Any]]] = []
        self.spec_requests: list[tuple[Access, Output]] = []
        self._call_fn = call_fn

    def specs(self, access: Access, output: Output) -> list[ToolSpec]:
        self.spec_requests.append((access, output))
        return list(self.specs_list)

    def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.call_log.append((name, copy.deepcopy(arguments)))
        if self._call_fn is not None:
            return self._call_fn(name, arguments)
        if name == "submit_report":
            return ToolOutcome(
                text="report accepted",
                is_error=False,
                finished=REPORT_OUTPUT,
                note="submitted report",
            )
        return ToolOutcome(
            text=f"contents of {arguments.get('path', '?')}",
            is_error=False,
            note=f"read {arguments.get('path', '?')}",
        )


def _raw_for(text: str, calls: list[ToolCall], marker: str = "") -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if marker:
        content.append({"type": "thinking", "thinking": marker, "signature": "sig"})
    if text:
        content.append({"type": "text", "text": text})
    for call in calls:
        content.append({
            "type": "tool_use",
            "id": call.id,
            "name": call.name,
            "input": call.arguments,
        })
    return {"role": "assistant", "content": content}


def tool_reply(
    *calls: ToolCall,
    text: str = "",
    usage: Usage | None = None,
    marker: str = "",
) -> Reply:
    return Reply(
        raw=_raw_for(text, list(calls), marker),
        text=text,
        tool_calls=list(calls),
        stop="tool_use",
        usage=usage or Usage(),
    )


def end_reply(text: str, usage: Usage | None = None) -> Reply:
    return Reply(
        raw=_raw_for(text, []),
        text=text,
        tool_calls=[],
        stop="end",
        usage=usage or Usage(),
    )


def length_reply(
    calls: list[ToolCall], text: str = "", usage: Usage | None = None,
) -> Reply:
    return Reply(
        raw=_raw_for(text, calls),
        text=text,
        tool_calls=calls,
        stop="length",
        usage=usage or Usage(),
    )


def make_request(
    tmp_path: Path,
    *,
    session_id: str = "s1",
    model: ModelRef | None = None,
    max_turns: int = 20,
    timeout_s: int = 60,
    task: str = "ORIGINAL TASK",
) -> RoleRequest:
    return RoleRequest(
        ticket_id="t-1",
        role="build",
        instructions="SYSTEM HELP",
        task=task,
        cwd=tmp_path,
        access=Access.WRITE,
        output=Output.REPORT,
        session_id=session_id,
        model=model or ModelRef("anthropic", "m1"),
        timeout_s=timeout_s,
        max_turns=max_turns,
    )


def make_harness(
    tmp_path: Path,
    clients: ScriptedClients,
    box: FakeBox,
    *,
    redact=lambda text: text,
    clock=lambda: 0.0,
    compact_after_tokens: int = 150_000,
) -> NativeHarness:
    return NativeHarness(
        clients.client_for,
        lambda request: box,
        tmp_path / "sessions",
        redact,
        clock=clock,
        compact_after_tokens=compact_after_tokens,
    )


def _session_data(tmp_path: Path, session_id: str = "s1") -> dict[str, Any]:
    path = tmp_path / "sessions" / f"{session_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_happy_path_writes_session_and_returns_validated_output(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [tool_reply(
            ToolCall("c1", "submit_report", {"summary": "yay"}),
            text="finishing",
            usage=Usage(input_tokens=30, output_tokens=7, cache_read_tokens=2),
        )],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)
    result = harness.run(request)

    assert result.status == Status.OK
    assert result.output == REPORT_OUTPUT
    assert result.text == "finishing"
    assert result.session_id == "s1"
    assert result.model == "m1"
    assert result.error is None
    assert result.usage == Usage(input_tokens=30, output_tokens=7, cache_read_tokens=2)
    assert box.spec_requests == [(Access.WRITE, Output.REPORT)]
    assert box.call_log == [("submit_report", {"summary": "yay"})]
    assert len(clients.calls) == 1
    call = clients.calls[0]
    assert call.max_tokens == 64_000
    assert call.system == "SYSTEM HELP"
    assert [tool["name"] for tool in call.tools] == ["read_file", "submit_report"]
    assert all("finishing" not in tool for tool in call.tools)
    assert call.session_id == "s1"

    path = tmp_path / "sessions" / "s1.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = _session_data(tmp_path)
    assert data["result"]["status"] == "ok"
    assert data["result"]["output"] == REPORT_OUTPUT


def test_tools_across_turns_and_history_is_append_only(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"}), text="turn one"),
            tool_reply(ToolCall("c2", "read_file", {"path": "b"}), text="turn two"),
            tool_reply(
                ToolCall("c3", "submit_report", {"summary": "done"}),
                text="done",
            ),
        ],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)
    result = harness.run(request)
    assert result.status == Status.OK
    assert len(clients.calls) == 3

    for earlier, later in zip(clients.calls, clients.calls[1:]):
        assert later.messages[:len(earlier.messages)] == earlier.messages

    second_messages = clients.calls[1].messages
    assert second_messages[-1]["kind"] == "tool_results"
    assert second_messages[-1]["results"] == [{
        "id": "c1", "text": "contents of a", "is_error": False,
    }]
    third_messages = clients.calls[2].messages
    assert third_messages[-1]["kind"] == "tool_results"
    assert third_messages[-1]["results"][0]["id"] == "c2"
    assert [name for name, _ in box.call_log] == [
        "read_file", "read_file", "submit_report",
    ]
    assert [args["path"] for name, args in box.call_log if name == "read_file"] == [
        "a", "b",
    ]


def test_crash_after_tool_ran_does_not_rerun_it(tmp_path: Path) -> None:
    read_calls = 0

    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        nonlocal read_calls
        if name == "read_file":
            read_calls += 1
            raise Crash()
        return ToolOutcome("report accepted", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox(call_fn)
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)

    with pytest.raises(Crash):
        harness.run(request)
    assert read_calls == 1

    result = harness.run(request)
    assert result.status == Status.OK
    assert result.output == REPORT_OUTPUT
    assert read_calls == 1
    assert len(clients.calls) == 2
    tool_results = clients.calls[1].messages[-1]
    assert tool_results["kind"] == "tool_results"
    assert tool_results["results"] == [{
        "id": "c1",
        "text": "interrupted: outcome unknown, inspect the state",
        "is_error": True,
    }]
    assert [name for name, _ in box.call_log].count("read_file") == 1


def test_crash_reuses_records_saved_for_completed_calls(tmp_path: Path) -> None:
    read_calls = 0

    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        nonlocal read_calls
        if name == "read_file":
            read_calls += 1
            if arguments["path"] == "bad":
                raise Crash()
            return ToolOutcome(
                f"contents of {arguments.get('path')}", False, None, None,
            )
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(
                ToolCall("c1", "read_file", {"path": "a"}),
                ToolCall("c2", "read_file", {"path": "bad"}),
            ),
            tool_reply(ToolCall("c3", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox(call_fn)
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)
    with pytest.raises(Crash):
        harness.run(request)
    assert read_calls == 2

    result = harness.run(request)
    assert result.status == Status.OK
    assert read_calls == 2
    results = clients.calls[1].messages[-1]["results"]
    assert results == [
        {"id": "c1", "text": "contents of a", "is_error": False},
        {
            "id": "c2",
            "text": "interrupted: outcome unknown, inspect the state",
            "is_error": True,
        },
    ]


def test_finished_session_returns_stored_result_without_model_call(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [tool_reply(ToolCall("c1", "submit_report", {"summary": "x"}))],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)
    first = harness.run(request)
    assert first.status == Status.OK
    assert len(clients.calls) == 1

    def no_client(model: ModelRef):
        raise AssertionError("client_for called for a finished session")

    fresh = NativeHarness(no_client, lambda req: box, tmp_path / "sessions", lambda t: t)
    second = fresh.run(request)
    assert second == first
    assert len(clients.calls) == 1
    assert len(box.call_log) == 1


def test_limit_is_not_stored_and_rerun_continues(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            ModelUnavailable("rate limited"),
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            ModelUnavailable("still limited"),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)

    first = harness.run(request)
    assert first.status == Status.LIMIT
    assert "rate limited" in (first.error or "")
    assert _session_data(tmp_path)["result"] is None
    assert _session_data(tmp_path)["segments"][-1]["messages"][0] == {
        "kind": "user", "text": "ORIGINAL TASK",
    }

    second = harness.run(request)
    assert second.status == Status.LIMIT
    data = _session_data(tmp_path)
    assert data["result"] is None
    assert len(data["segments"][-1]["messages"]) == 3
    assert data["segments"][-1]["messages"][-1]["kind"] == "tool_results"

    third = harness.run(request)
    assert third.status == Status.OK
    assert third.output == REPORT_OUTPUT
    assert len(clients.calls) == 4
    assert clients.calls[2].messages[:len(clients.calls[1].messages)] == (
        clients.calls[1].messages
    )


def test_end_without_finishing_reminds_twice_then_fails(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [end_reply("one"), end_reply("two"), end_reply("three")],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.FAILED
    assert "without finishing" in (result.error or "")
    assert len(clients.calls) == 3
    assert box.call_log == []
    reminders = [
        message
        for message in clients.calls[2].messages
        if message.get("kind") == "user" and "not finished" in message.get("text", "")
    ]
    assert len(reminders) == 2
    assert _session_data(tmp_path)["result"]["status"] == "failed"


def test_invalid_finishing_arguments_return_error_then_succeed(tmp_path: Path) -> None:
    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if not arguments.get("summary"):
            return ToolOutcome("validation error: summary is required", True, None, None)
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "submit_report", {"bad": True})),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "good"})),
        ],
    })
    box = FakeBox(call_fn)
    result = make_harness(tmp_path, clients, box).run(make_request(tmp_path))
    assert result.status == Status.OK
    assert result.output == REPORT_OUTPUT
    assert len(clients.calls) == 2
    results = clients.calls[1].messages[-1]["results"]
    assert results == [{
        "id": "c1",
        "text": "validation error: summary is required",
        "is_error": True,
    }]


def test_mixed_finishing_call_gets_error_and_does_not_count_as_invalid(
    tmp_path: Path,
) -> None:
    script: list[Reply] = []
    for number in range(3):
        script.append(tool_reply(
            ToolCall(f"r{number}", "read_file", {"path": "a"}),
            ToolCall(f"f{number}", "submit_report", {"summary": "early"}),
        ))
    script.append(tool_reply(
        ToolCall("f-final", "submit_report", {"summary": "done"}),
    ))
    clients = ScriptedClients({"m1": script})
    box = FakeBox()
    result = make_harness(tmp_path, clients, box).run(make_request(tmp_path))
    assert result.status == Status.OK
    assert result.output == REPORT_OUTPUT
    assert len(clients.calls) == 4
    assert [name for name, _ in box.call_log] == [
        "read_file", "read_file", "read_file", "submit_report",
    ]
    results = clients.calls[1].messages[-1]["results"]
    assert results[0]["id"] == "r0"
    assert results[0]["is_error"] is False
    assert results[1] == {
        "id": "f0",
        "text": "call it alone, after you have seen the other results",
        "is_error": True,
    }
    assert _session_data(tmp_path)["invalid_finishing"] == 0


def test_too_many_invalid_finishing_calls_fails(tmp_path: Path) -> None:
    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome("validation error", True, None, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "submit_report", {})),
            tool_reply(ToolCall("c2", "submit_report", {})),
            tool_reply(ToolCall("c3", "submit_report", {})),
            tool_reply(ToolCall("c4", "submit_report", {"summary": "ok"})),
        ],
    })
    box = FakeBox(call_fn)
    result = make_harness(tmp_path, clients, box).run(make_request(tmp_path))
    assert result.status == Status.FAILED
    assert "invalid finishing" in (result.error or "")
    assert len(clients.calls) == 3


def test_invalid_tool_arguments_are_not_executed(tmp_path: Path) -> None:
    invalid_call = ToolCall("c1", "read_file", {}, invalid=True)
    reply = Reply(
        raw=_raw_for("", [invalid_call]),
        text="",
        tool_calls=[invalid_call],
        stop="tool_use",
    )
    clients = ScriptedClients({
        "m1": [
            reply,
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox()
    result = make_harness(tmp_path, clients, box).run(make_request(tmp_path))
    assert result.status == Status.OK
    assert [name for name, _ in box.call_log] == ["submit_report"]
    results = clients.calls[1].messages[-1]["results"]
    assert results[0]["id"] == "c1"
    assert results[0]["is_error"] is True
    assert "JSON" in results[0]["text"]


def test_length_never_runs_possibly_truncated_calls(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            length_reply([ToolCall("c1", "read_file", {"path": "a"})], text="cut"),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox()
    result = make_harness(tmp_path, clients, box).run(make_request(tmp_path))
    assert result.status == Status.OK
    assert [name for name, _ in box.call_log] == ["submit_report"]
    results = clients.calls[1].messages[-1]["results"]
    assert results[0]["id"] == "c1"
    assert results[0]["is_error"] is True
    assert "max_tokens" in results[0]["text"]


def test_length_without_calls_asks_to_continue(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            length_reply([], text="partial"),
            tool_reply(ToolCall("c1", "submit_report", {"summary": "done"})),
        ],
    })
    result = make_harness(tmp_path, clients, FakeBox()).run(make_request(tmp_path))
    assert result.status == Status.OK
    last = clients.calls[1].messages[-1]
    assert last["kind"] == "user"
    assert "token limit" in last["text"]


def test_refusal_fails_and_is_stored(tmp_path: Path) -> None:
    reply = Reply(
        raw=_raw_for("no", []),
        text="no",
        tool_calls=[],
        stop="refusal",
    )
    clients = ScriptedClients({"m1": [reply]})
    harness = make_harness(tmp_path, clients, FakeBox())
    request = make_request(tmp_path)
    result = harness.run(request)
    assert result.status == Status.FAILED
    assert "refused" in (result.error or "")
    assert len(clients.calls) == 1
    assert _session_data(tmp_path)["result"]["status"] == "failed"
    again = harness.run(request)
    assert again.status == Status.FAILED
    assert len(clients.calls) == 1


def test_max_turns_returns_turns_without_storing_and_rerun_continues(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            tool_reply(ToolCall("c2", "read_file", {"path": "b"})),
            tool_reply(ToolCall("c3", "submit_report", {"summary": "late"})),
        ],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path, max_turns=2)
    result = harness.run(request)
    assert result.status == Status.TURNS
    assert result.error == "max turns exceeded (2)"
    assert len(clients.calls) == 2
    assert [name for name, _ in box.call_log] == ["read_file", "read_file"]
    data = _session_data(tmp_path)
    assert data["result"] is None
    assert data["turns"] == 2
    assert len(data["segments"]) == 1

    again = harness.run(request)
    assert again.status == Status.OK
    assert again.output == REPORT_OUTPUT
    assert len(clients.calls) == 3
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 2
    assert data["turns"] == 1
    handoff = data["segments"][1]["messages"][0]["text"]
    assert "turn limit continuation" in handoff
    assert "ORIGINAL TASK" in handoff
    assert "check git_diff first; do not redo finished work" in handoff


def test_max_turns_twice_then_finish_has_three_segments(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            tool_reply(ToolCall("c2", "read_file", {"path": "b"})),
            tool_reply(ToolCall("c3", "read_file", {"path": "c"})),
            tool_reply(ToolCall("c4", "read_file", {"path": "d"})),
            tool_reply(ToolCall("c5", "read_file", {"path": "e"})),
            tool_reply(ToolCall("c6", "submit_report", {"summary": "done"})),
        ],
    })
    box = FakeBox()
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path, max_turns=2)

    first = harness.run(request)
    assert first.status == Status.TURNS
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 1
    assert data["turns"] == 2
    assert data["result"] is None

    second = harness.run(request)
    assert second.status == Status.TURNS
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 2
    assert data["turns"] == 2
    assert data["result"] is None
    assert "turn limit continuation" in data["segments"][1]["messages"][0]["text"]

    third = harness.run(request)
    assert third.status == Status.OK
    assert third.output == REPORT_OUTPUT
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 3
    assert data["turns"] == 2
    assert data["result"]["status"] == "ok"
    for segment in data["segments"][1:]:
        assert "turn limit continuation" in segment["messages"][0]["text"]
    assert len(clients.calls) == 6
    assert [name for name, _ in box.call_log] == [
        "read_file", "read_file", "read_file", "read_file", "read_file", "submit_report",
    ]


def test_wall_clock_timeout(tmp_path: Path) -> None:
    now = [0.0]

    def advance_and_reply() -> Reply:
        now[0] = 20.0
        return end_reply("still thinking")

    clients = ScriptedClients({"m1": [advance_and_reply]})
    harness = make_harness(tmp_path, clients, FakeBox(), clock=lambda: now[0])
    request = make_request(tmp_path, timeout_s=10)
    result = harness.run(request)
    assert result.status == Status.TIMEOUT
    assert "wall clock" in (result.error or "")
    assert len(clients.calls) == 1
    assert _session_data(tmp_path)["result"]["status"] == "timeout"
    again = harness.run(request)
    assert again.status == Status.TIMEOUT
    assert len(clients.calls) == 1


def test_model_rejected_fails_and_is_stored(tmp_path: Path) -> None:
    clients = ScriptedClients({"m1": [ModelRejected("HTTP 400: bad request")]})
    harness = make_harness(tmp_path, clients, FakeBox())
    request = make_request(tmp_path)
    result = harness.run(request)
    assert result.status == Status.FAILED
    assert "bad request" in (result.error or "")
    again = harness.run(request)
    assert again.status == Status.FAILED
    assert len(clients.calls) == 1


def test_tool_exception_becomes_error_result_not_loop_end(tmp_path: Path) -> None:
    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "read_file":
            raise RuntimeError("disk exploded")
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    result = make_harness(tmp_path, clients, FakeBox(call_fn)).run(
        make_request(tmp_path),
    )
    assert result.status == Status.OK
    results = clients.calls[1].messages[-1]["results"]
    assert results[0]["is_error"] is True
    assert "disk exploded" in results[0]["text"]


@pytest.mark.parametrize(
    "new_model",
    [ModelRef("openai", "m2"), ModelRef("anthropic", "m2")],
)
def test_model_change_starts_new_segment_without_old_raw(
    tmp_path: Path, new_model: ModelRef,
) -> None:
    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "read_file":
            raise Crash()
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [tool_reply(
            ToolCall("c1", "read_file", {"path": "a"}),
            text="old model text",
            marker="OLD_RAW_MARKER",
        )],
    })
    box = FakeBox(call_fn)
    harness = make_harness(tmp_path, clients, box)
    request = make_request(tmp_path)
    with pytest.raises(Crash):
        harness.run(request)
    assert len(_session_data(tmp_path)["segments"]) == 1

    clients.push("m2", tool_reply(
        ToolCall("c2", "submit_report", {"summary": "new"}),
        text="new model text",
    ))
    changed = make_request(tmp_path, model=new_model)
    result = harness.run(changed)
    assert result.status == Status.OK
    assert len(clients.calls) == 2
    second_call = clients.calls[1]
    assert second_call.model == new_model
    assert second_call.session_id == "s1"
    assert len(second_call.messages) == 1
    assert second_call.messages[0]["kind"] == "user"
    assert "OLD_RAW_MARKER" not in json.dumps(second_call.messages)
    text = second_call.messages[0]["text"]
    assert "ORIGINAL TASK" in text
    assert "old model text" in text
    assert "check git_diff first; do not redo finished work" in text
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 2
    assert "OLD_RAW_MARKER" in json.dumps(data["segments"][0]["messages"])
    assert [name for name, _ in box.call_log].count("read_file") == 1


def test_compaction_by_token_threshold(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            tool_reply(
                ToolCall("c1", "read_file", {"path": "a"}),
                text="working on it",
                usage=Usage(input_tokens=101, output_tokens=1),
            ),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })

    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "read_file":
            return ToolOutcome("read", False, None, "wrote src/x.py")
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    box = FakeBox(call_fn)
    harness = make_harness(
        tmp_path, clients, box, compact_after_tokens=100,
    )
    request = make_request(tmp_path)
    result = harness.run(request)
    assert result.status == Status.OK
    assert len(clients.calls) == 2
    second_messages = clients.calls[1].messages
    assert len(second_messages) == 1
    assert second_messages[0]["kind"] == "user"
    text = second_messages[0]["text"]
    assert "ORIGINAL TASK" in text
    assert "wrote src/x.py" in text
    assert "working on it" in text
    assert "check git_diff first; do not redo finished work" in text
    data = _session_data(tmp_path)
    assert len(data["segments"]) == 2
    assert len(data["segments"][0]["messages"]) > 1


def test_context_too_long_compacts_then_succeeds(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            ContextTooLong("prompt too long"),
            tool_reply(ToolCall("c1", "submit_report", {"summary": "done"})),
        ],
    })
    harness = make_harness(tmp_path, clients, FakeBox())
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.OK
    assert len(clients.calls) == 2
    second_messages = clients.calls[1].messages
    assert len(second_messages) == 1
    assert second_messages[0]["kind"] == "user"
    assert "ORIGINAL TASK" in second_messages[0]["text"]
    assert "check git_diff first; do not redo finished work" in second_messages[0]["text"]
    assert len(_session_data(tmp_path)["segments"]) == 2


def test_context_too_long_twice_in_a_row_fails(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [
            ContextTooLong("prompt too long"),
            ContextTooLong("still too long"),
            tool_reply(ToolCall("c1", "submit_report", {"summary": "never"})),
        ],
    })
    harness = make_harness(tmp_path, clients, FakeBox())
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.FAILED
    assert "context too long twice" in (result.error or "")
    assert len(clients.calls) == 2
    assert len(_session_data(tmp_path)["segments"]) == 2
    assert _session_data(tmp_path)["result"]["status"] == "failed"


def test_secret_in_tool_result_is_redacted_from_session(tmp_path: Path) -> None:
    secret = "sk-super-secret-123456"

    def redact(text: str) -> str:
        return text.replace(secret, "[REDACTED]")

    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "read_file":
            return ToolOutcome(
                text=f"file says {secret}",
                is_error=False,
                note=f"wrote file with {secret}",
            )
        return ToolOutcome("ok", False, REPORT_OUTPUT, None)

    clients = ScriptedClients({
        "m1": [
            tool_reply(ToolCall("c1", "read_file", {"path": "a"})),
            tool_reply(ToolCall("c2", "submit_report", {"summary": "done"})),
        ],
    })
    harness = make_harness(tmp_path, clients, FakeBox(call_fn), redact=redact)
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.OK
    path = tmp_path / "sessions" / "s1.json"
    raw = path.read_text(encoding="utf-8")
    assert secret not in raw
    assert "[REDACTED]" in raw
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert secret not in json.dumps(clients.calls[1].messages)
    assert "[REDACTED]" in clients.calls[1].messages[-1]["results"][0]["text"]
    assert sorted(item.name for item in (tmp_path / "sessions").iterdir()) == ["s1.json"]


@pytest.mark.parametrize(
    "bad_id",
    ["../escape", "a/b", "", "x" * 121, "with space", "back\\slash"],
)
def test_invalid_session_id_cannot_escape_sessions_dir(
    tmp_path: Path, bad_id: str,
) -> None:
    clients = ScriptedClients({"m1": []})
    box = FakeBox()
    result = make_harness(tmp_path, clients, box).run(
        make_request(tmp_path, session_id=bad_id),
    )
    assert result.status == Status.FAILED
    assert "invalid session id" in (result.error or "")
    assert not (tmp_path / "escape.json").exists()
    sessions = tmp_path / "sessions"
    assert not sessions.exists() or list(sessions.iterdir()) == []
    assert clients.calls == []
    assert box.call_log == []


def test_session_id_max_length_is_accepted(tmp_path: Path) -> None:
    session_id = "a" * 120
    clients = ScriptedClients({
        "m1": [tool_reply(ToolCall("c1", "submit_report", {"summary": "ok"}))],
    })
    result = make_harness(tmp_path, clients, FakeBox()).run(
        make_request(tmp_path, session_id=session_id),
    )
    assert result.status == Status.OK
    assert (tmp_path / "sessions" / f"{session_id}.json").is_file()


def test_create_missing_key_returns_limit_at_run_not_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    box = FakeBox()
    fake_tools = types.ModuleType("factory_graph.harness.tools")
    fake_tools.create_toolbox = lambda request, deps: box  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "factory_graph.harness.tools", fake_tools)

    secret_names: list[str] = []

    def secret(name: str) -> str | None:
        secret_names.append(name)
        return None

    deps = HarnessDeps(
        state_dir=tmp_path,
        secret=secret,
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=cast(Checks, object()),
    )
    settings = {
        "kind": "anthropic",
        "base_url": None,
        "api_key_env": "ANTHROPIC_API_KEY",
        "session_header": None,
        "credentials": None,
    }
    harness = create("anthropic", settings, deps)
    assert harness.name == "native"
    assert secret_names == []
    assert harness.capabilities().resume is True

    result = harness.run(make_request(tmp_path))
    assert result.status == Status.LIMIT
    assert result.permanent is True
    assert "ANTHROPIC_API_KEY is not set" in (result.error or "")
    assert secret_names == ["ANTHROPIC_API_KEY"]
    assert _session_data(tmp_path)["result"] is None
    assert box.call_log == []

    openai_settings = {
        "kind": "openai",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "OPENCODE_API_KEY",
        "session_header": "x-opencode-session",
        "credentials": None,
    }
    openai_harness = create("opencode-go", openai_settings, deps)
    openai_result = openai_harness.run(make_request(tmp_path, session_id="s2"))
    assert openai_result.status == Status.LIMIT
    assert openai_result.permanent is True
    assert "OPENCODE_API_KEY is not set" in (openai_result.error or "")
    assert _session_data(tmp_path, "s2")["result"] is None

    with pytest.raises(ValueError):
        create("broken", {"kind": "unknown"}, deps)


def test_create_max_output_tokens_defaults_and_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import factory_graph.harness.models as models

    seen: list[tuple[str, int]] = []

    class FakeAnthropic:
        def __init__(self, api_key: str, *, base_url: str | None = None, **kwargs):
            self.api_key = api_key

        def complete(self, *args, **kwargs):
            max_tokens = args[4]
            seen.append(("anthropic", max_tokens))
            raise ModelUnavailable("stop")

    class FakeOpenAI:
        def __init__(
            self, api_key: str, *, base_url: str | None = None,
            session_header: str | None = None, **kwargs,
        ):
            self.api_key = api_key

        def complete(self, *args, **kwargs):
            max_tokens = args[4]
            seen.append(("openai", max_tokens))
            raise ModelUnavailable("stop")

    monkeypatch.setattr(models, "AnthropicClient", FakeAnthropic)
    monkeypatch.setattr(models, "OpenAICompatibleClient", FakeOpenAI)

    deps = HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: "test-key",
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=cast(Checks, object()),
    )
    anthropic_settings = {
        "kind": "anthropic", "api_key_env": "ANTHROPIC_API_KEY",
    }
    openai_settings = {
        "kind": "openai", "api_key_env": "OPENCODE_API_KEY",
        "session_header": "x-opencode-session",
    }
    cases = [
        ("p-a", anthropic_settings, "anthropic", 64_000),
        ("p-o", openai_settings, "openai", 32_000),
        (
            "p-a2",
            {**anthropic_settings, "max_output_tokens": 1234},
            "anthropic", 1234,
        ),
        (
            "p-o2",
            {**openai_settings, "max_output_tokens": 4321},
            "openai", 4321,
        ),
    ]
    for number, (provider, settings, kind, expected) in enumerate(cases):
        harness = create(provider, settings, deps)
        result = harness.run(make_request(
            tmp_path,
            session_id=f"mt-{number}",
            model=ModelRef(provider, "m"),
        ))
        assert result.status == Status.LIMIT
        assert seen[-1] == (kind, expected)

    with pytest.raises(ValueError):
        create(
            "p-bad",
            {**anthropic_settings, "max_output_tokens": 0},
            deps,
        )


def test_create_missing_key_with_real_tools(tmp_path: Path) -> None:
    deps = HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: None,
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=cast(Checks, object()),
    )
    harness = create(
        "anthropic",
        {"kind": "anthropic", "api_key_env": "ANTHROPIC_API_KEY"},
        deps,
    )
    result = harness.run(make_request(tmp_path, session_id="real-tools"))
    assert result.status == Status.LIMIT
    assert result.permanent is True
    assert "ANTHROPIC_API_KEY is not set" in (result.error or "")
    data = _session_data(tmp_path / "state", "real-tools")
    assert data["result"] is None


def test_permanent_model_unavailable_is_marked_permanent(tmp_path: Path) -> None:
    clients = ScriptedClients({
        "m1": [ModelUnavailable("HTTP 404: unknown model", permanent=True)],
    })
    result = make_harness(tmp_path, clients, FakeBox()).run(make_request(tmp_path))
    assert result.status == Status.LIMIT
    assert result.permanent is True
    assert "unknown model" in (result.error or "")


def test_deadline_passed_in_model_call_is_timeout_not_limit(tmp_path: Path) -> None:
    now = [0.0]

    def expire() -> Reply:
        now[0] = 61.0
        raise ModelUnavailable("p: request timed out")

    clients = ScriptedClients({"m1": [expire]})
    harness = make_harness(
        tmp_path, clients, FakeBox(), clock=lambda: now[0],
    )
    request = make_request(tmp_path, timeout_s=60)
    result = harness.run(request)
    assert result.status == Status.TIMEOUT
    assert result.permanent is False
    assert "wall clock" in (result.error or "")
    assert _session_data(tmp_path)["result"]["status"] == "timeout"


def test_non_utf8_file_name_does_not_break_native_session(tmp_path: Path) -> None:
    from factory_graph.contracts import DiffResult, HarnessDeps
    from factory_graph.harness.tools import create_toolbox

    bad = os.fsencode(str(tmp_path)) + b"/caf\xe9.txt"
    fd = os.open(bad, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        deps = HarnessDeps(
            state_dir=tmp_path / "state",
            secret=lambda name: None,
            redact=lambda text: text,
            diff=lambda cwd, path: DiffResult(files=(), text=""),
            checks=cast(Checks, object()),
        )
        clients = ScriptedClients({
            "m1": [
                tool_reply(ToolCall("c1", "list_dir", {"path": "."})),
                tool_reply(ToolCall("c2", "submit_report", REPORT_OUTPUT)),
            ],
        })
        harness = NativeHarness(
            clients.client_for,
            lambda request: create_toolbox(request, deps),
            tmp_path / "sessions",
            lambda text: text,
        )
        result = harness.run(make_request(tmp_path))
        assert result.status == Status.OK
        data = (tmp_path / "sessions" / "s1.json").read_text(encoding="utf-8")
        assert "udce9" in data
        first_results = clients.calls[1].messages[-1]["results"]
        assert "\\udce9" in first_results[0]["text"]
        assert "\udce9" not in json.dumps(first_results)
    finally:
        os.unlink(bad)


def test_create_passes_reasoning_effort_support_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import factory_graph.harness.models as models

    seen: list[dict[str, Any]] = []

    class FakeOpenAI:
        def __init__(self, api_key: str, **kwargs: Any):
            seen.append(kwargs)

        def complete(self, *args: Any, **kwargs: Any):
            raise ModelUnavailable("stop")

    monkeypatch.setattr(models, "OpenAICompatibleClient", FakeOpenAI)
    deps = HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: "test-key",
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=cast(Checks, object()),
    )
    settings = {
        "kind": "openai", "api_key_env": "OPENCODE_API_KEY",
        "session_header": "x-opencode-session",
        "supports_reasoning_effort": True,
    }
    harness = create("opencode-go", settings, deps)
    result = harness.run(make_request(
        tmp_path, session_id="effort-on",
        model=ModelRef("opencode-go", "m"),
    ))
    assert result.status == Status.LIMIT
    assert seen[-1]["supports_reasoning_effort"] is True

    second = create("opencode-go", {k: v for k, v in settings.items()
                                    if k != "supports_reasoning_effort"}, deps)
    off_result = second.run(make_request(
        tmp_path, session_id="effort-off",
        model=ModelRef("opencode-go", "m"),
    ))
    assert off_result.status == Status.LIMIT
    assert seen[-1]["supports_reasoning_effort"] is False

    with pytest.raises(ValueError):
        create("opencode-go", {**settings, "supports_reasoning_effort": "yes"}, deps)


# --- what a new segment knows, and runs that only read -------------------------

def _reads(count: int, tokens: int = 101, name: str = "read_file") -> list[Reply]:
    return [
        tool_reply(
            ToolCall(f"r{i}", name, {"path": f"src/f{i}.py", "offset": i}),
            usage=Usage(input_tokens=tokens),
        )
        for i in range(count)
    ]


def _read_box(text: str = "def f(): ...", note: str | None = None) -> FakeBox:
    def call_fn(name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "submit_report":
            return ToolOutcome("ok", False, REPORT_OUTPUT, None)
        return ToolOutcome(text, False, None, note)
    return FakeBox(call_fn)


def _done() -> Reply:
    return tool_reply(ToolCall("end", "submit_report", {"summary": "done"}))


def _handoff(clients: ScriptedClients, call: int) -> str:
    return clients.calls[call].messages[0]["text"]


def test_handoff_lists_reads_once_and_apart_from_the_notes(tmp_path: Path) -> None:
    same = ToolCall("a", "read_file", {"path": "src/a.py", "offset": 28000})
    clients = ScriptedClients({"m1": [
        tool_reply(same),
        tool_reply(ToolCall("b", "search", {"pattern": "def run"})),
        tool_reply(ToolCall("c", "read_file", {"path": "src/a.py", "offset": 28000}),
                   usage=Usage(input_tokens=101)),
        _done(),
    ]})
    harness = make_harness(tmp_path, clients, _read_box("RESULT TEXT"), compact_after_tokens=100)
    assert harness.run(make_request(tmp_path)).status == Status.OK
    text = _handoff(clients, 3)
    listed = text[text.index("Already read or searched"):text.index("Latest results")]
    assert listed.count('"offset": 28000') == 1
    assert '- search {"pattern": "def run"}' in listed
    assert "RESULT TEXT" in text[text.index("Latest results"):]
    assert "Do not explore the project again" in text
    data = _session_data(tmp_path)
    assert data["notes"] == []
    assert len(data["reads"]) == 2


def test_handoff_of_reads_has_a_limit(tmp_path: Path) -> None:
    import factory_graph.harness.native as native

    clients = ScriptedClients({"m1": [*_reads(299, tokens=1), *_reads(1), _done()]})
    harness = make_harness(tmp_path, clients, _read_box("x" * 30_000), compact_after_tokens=100)
    result = harness.run(make_request(tmp_path, max_turns=400, task="T"))
    assert result.status == Status.OK
    data = _session_data(tmp_path)
    assert len(data["reads"]) <= native.MAX_READS
    assert len(data["excerpts"]) == native.MAX_EXCERPTS
    most = native.MAX_READS_CHARS + native.MAX_EXCERPTS * (native.MAX_EXCERPT_CHARS + native.MAX_READ_CHARS + 20)
    text = _handoff(clients, 300)
    assert len(text) < most + 3_000
    assert "src/f298.py" in text and "src/f1.py" not in text         # the newest stay


def test_reads_and_excerpts_are_redacted(tmp_path: Path) -> None:
    secret = 'sk-"quoted"-SECRET'
    clients = ScriptedClients({"m1": [
        tool_reply(ToolCall("a", "search", {"pattern": secret}), usage=Usage(input_tokens=101)), _done(),
    ]})
    harness = make_harness(
        tmp_path, clients, _read_box(f"key = {secret}"), compact_after_tokens=100,
        redact=lambda text: text.replace(secret, "[REDACTED]"),
    )
    assert harness.run(make_request(tmp_path)).status == Status.OK
    assert "[REDACTED]" in _handoff(clients, 1)
    data = _session_data(tmp_path)
    assert "SECRET" not in _handoff(clients, 1)
    assert "SECRET" not in json.dumps([data["reads"], data["excerpts"]])


def test_session_saved_before_reads_were_kept_still_loads(tmp_path: Path) -> None:
    clients = ScriptedClients({"m1": [*_reads(1), ModelUnavailable("down")]})
    trees: list[Path] = []

    def tree(cwd: Path) -> str:
        trees.append(cwd)
        return "same"

    harness = make_harness(tmp_path, clients, _read_box(), compact_after_tokens=1000)
    harness.tree = tree
    assert harness.run(make_request(tmp_path)).status == Status.LIMIT
    path = tmp_path / "sessions" / "s1.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    for key in ("reads", "excerpts", "start_tree"):
        del old[key]
    path.write_text(json.dumps(old), encoding="utf-8")
    trees.clear()
    clients.push("m1", *_reads(5), _done())
    harness.compact_after_tokens = 100
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.OK          # five times full, and nobody knows where it started
    assert trees == []


@pytest.mark.parametrize("failure", ["tokens", "too_long"])
def test_a_writer_that_only_reads_is_told_twice_and_then_stopped(tmp_path: Path, failure: str) -> None:
    if failure == "tokens":
        script = _reads(6)
    else:
        script = [item for reply in _reads(6, tokens=1) for item in (ContextTooLong("full"), reply)]
    clients = ScriptedClients({"m1": script})
    harness = make_harness(tmp_path, clients, _read_box(), compact_after_tokens=100)
    harness.tree = lambda cwd: "same"
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.FAILED
    assert "no progress" in (result.error or "") and "3 times" in (result.error or "")
    texts = [call.messages[0]["text"] for call in clients.calls if len(call.messages) == 1]
    first, second = texts[-2:]
    assert "Start implementing now" in first and "the run is stopped" not in first
    assert "Start implementing now" in second and "the run is stopped" in second
    assert _session_data(tmp_path)["result"]["status"] == "failed"


def test_a_writer_that_changed_the_worktree_may_fill_its_context_again(tmp_path: Path) -> None:
    # The change comes from a command: no file tool was used, only the worktree tells.
    clients = ScriptedClients({"m1": [*_reads(6), _done()]})
    harness = make_harness(tmp_path, clients, _read_box(note="ran command"), compact_after_tokens=100)
    trees = iter(["start", "start", "start", "changed"])
    harness.tree = lambda cwd: next(trees)
    assert harness.run(make_request(tmp_path)).status == Status.OK
    assert "Start implementing now" in _handoff(clients, 2)
    assert "Start implementing now" not in _handoff(clients, 3)


@pytest.mark.parametrize("access", [Access.READ, Access.VERIFY])
def test_a_role_that_cannot_write_is_never_stopped_for_reading(tmp_path: Path, access: Access) -> None:
    from dataclasses import replace

    def tree(cwd: Path) -> str:
        raise AssertionError("not asked for this role")

    clients = ScriptedClients({"m1": [*_reads(6), _done()]})
    harness = make_harness(tmp_path, clients, _read_box(), compact_after_tokens=100)
    harness.tree = tree
    result = harness.run(replace(make_request(tmp_path), access=access))
    assert result.status == Status.OK
    assert all("Start implementing" not in call.messages[0]["text"] for call in clients.calls)


def test_a_worktree_that_cannot_be_told_stops_nobody(tmp_path: Path) -> None:
    clients = ScriptedClients({"m1": [*_reads(6), _done()]})
    harness = make_harness(tmp_path, clients, _read_box(), compact_after_tokens=100)
    answers = iter(["start"])
    harness.tree = lambda cwd: next(answers, None)
    assert harness.run(make_request(tmp_path)).status == Status.OK


def test_one_request_never_gets_more_than_its_own_limit_or_the_time_left(tmp_path: Path) -> None:
    now = [0.0]

    def slow() -> Reply:
        now[0] += 550.0
        return _reads(1)[0]

    clients = ScriptedClients({"m1": [slow, slow, _done()]})
    harness = make_harness(tmp_path, clients, _read_box(), clock=lambda: now[0])
    assert harness.run(make_request(tmp_path, timeout_s=1300)).status == Status.OK
    assert [call.timeout_s for call in clients.calls] == [600, 600, 200.0]


@pytest.mark.parametrize("value", [0, -1, True, "600", 1.5])
def test_create_refuses_a_bad_request_timeout(tmp_path: Path, value: Any) -> None:
    deps = HarnessDeps(
        state_dir=tmp_path, secret=lambda name: None, redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""), checks=cast(Checks, object()),
    )
    settings = {"kind": "openai", "api_key_env": "K"}
    assert create("p", settings, deps).request_timeout_s == 600
    assert create("p", {**settings, "request_timeout_s": 90}, deps).request_timeout_s == 90
    with pytest.raises(ValueError):
        create("p", {**settings, "request_timeout_s": value}, deps)


# --- the agent that looks at one that seems stuck ------------------------------

def test_an_idle_run_gets_advice_once_and_the_next_segment_reads_it(tmp_path: Path) -> None:
    from factory_graph.contracts import Advice

    clients = ScriptedClients({"m1": [*_reads(2), _done()]})
    harness = make_harness(tmp_path, clients, _read_box("RESULT"), compact_after_tokens=100)
    harness.tree = lambda cwd: "same"
    asked: list[str] = []

    def advise(request: RoleRequest, done: str) -> Advice:
        asked.append(done)
        return Advice(decision="wait", summary="s", guidance="Begin with src/f0.py")

    harness.advise = advise
    assert harness.run(make_request(tmp_path)).status == Status.OK
    assert len(asked) == 1 and "src/f0.py" in asked[0]
    assert "suggests: Begin with src/f0.py" in _handoff(clients, 1)
    assert "suggests" not in _handoff(clients, 2)


def test_an_idle_run_that_needs_a_person_stops(tmp_path: Path) -> None:
    from factory_graph.contracts import Advice

    clients = ScriptedClients({"m1": _reads(1)})
    harness = make_harness(tmp_path, clients, _read_box(), compact_after_tokens=100)
    harness.tree = lambda cwd: "same"
    harness.advise = lambda request, done: Advice(decision="ask", summary="It needs a decision")
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.FAILED and "It needs a decision" in (result.error or "")
    assert len(clients.calls) == 1


def test_a_tool_can_stop_the_whole_run(tmp_path: Path) -> None:
    clients = ScriptedClients({"m1": [tool_reply(ToolCall("a", "run_command", {"command": "pnpm test"}))]})
    box = FakeBox(lambda name, arguments: ToolOutcome("ended", True, None, "ran it", stop="Install the packages"))
    harness = make_harness(tmp_path, clients, box)
    result = harness.run(make_request(tmp_path))
    assert result.status == Status.FAILED and "Install the packages" in (result.error or "")
    assert len(clients.calls) == 1
