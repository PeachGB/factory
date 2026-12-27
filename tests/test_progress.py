from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory_graph.contracts import (
    Access,
    CommandResult,
    DiffResult,
    HarnessDeps,
    ModelRef,
    Output,
    Progress,
    RoleRequest,
    Status,
    Usage,
)
from factory_graph.harness.models import Reply, ToolCall
from factory_graph.harness.native import NativeHarness
from factory_graph.harness.tools import create_toolbox

REPORT_OUTPUT = {
    "summary": "done",
    "files_changed": ["a.txt"],
    "checks_run": [],
    "risks": [],
    "follow_ups": [],
}


class _Checks:
    def run(self, command, cwd, access, timeout_s):
        return CommandResult(exit_code=0, output="ok")


def _deps(tmp_path: Path, progress) -> HarnessDeps:
    return HarnessDeps(
        state_dir=tmp_path / "state",
        secret=lambda name: None,
        redact=lambda text: text.replace("secret", "[redacted]"),
        diff=lambda cwd, path: DiffResult(files=("a.txt",), text="diff"),
        checks=_Checks(),
        progress=progress,
    )


def _request(tmp_path: Path, *, access: Access = Access.READ,
             output: Output = Output.REPORT) -> RoleRequest:
    return RoleRequest(
        ticket_id="t-1",
        role="build",
        instructions="instructions",
        task="task",
        cwd=tmp_path / "wt",
        access=access,
        output=output,
        session_id="s1",
        model=ModelRef(provider="p", model="m2"),
        timeout_s=30,
        max_turns=10,
    )


def _worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    return wt


def test_toolbox_reports_one_tool_progress_per_call(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    deps = _deps(tmp_path, seen.append)
    request = _request(tmp_path, access=Access.WRITE)
    box = create_toolbox(request, deps)

    content = "hola " + ("x" * 200) + " secret"
    outcome = box.call("write_file", {"path": "a.txt", "content": content})
    assert outcome.is_error is False
    assert (wt / "a.txt").read_text(encoding="utf-8") == content
    assert len(seen) == 1
    event = seen[0]
    assert event.session_id == "s1" and event.kind == "tool"
    data = event.data
    assert data["name"] == "write_file" and data["ok"] is True
    assert data["args"] == {"path": "a.txt", "chars": len(content)}
    assert "content" not in data["args"]
    assert "secret" not in str(data)
    assert data["result"] == "wrote a.txt"
    assert "note" in data and isinstance(data["note"], str)
    assert isinstance(data["ms"], int) and data["ms"] >= 0

    outcome = box.call("edit_file", {
        "path": "a.txt", "old": "hola", "new": "chau secret",
    })
    assert outcome.is_error is False
    assert len(seen) == 2
    data = seen[1].data
    assert data["name"] == "edit_file" and data["ok"] is True
    assert data["args"] == {"path": "a.txt", "old_chars": 4, "new_chars": 11}
    assert "old" not in data["args"] and "new" not in data["args"]

    failed = box.call("write_file", {"path": "a.txt"})
    assert failed.is_error is True
    assert len(seen) == 3
    assert seen[2].data["ok"] is False and "error" in seen[2].data["result"]

    read = box.call("read_file", {"path": "a.txt"})
    assert read.is_error is False
    assert "note" not in seen[3].data

    finished = box.call("submit_report", REPORT_OUTPUT)
    assert finished.is_error is False
    assert len(seen) == 5
    assert seen[4].data["name"] == "submit_report"
    assert seen[4].data["ok"] is True


def test_toolbox_progress_callback_raising_changes_nothing(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    raised: list[Progress] = []

    def broken(event: Progress) -> None:
        raised.append(event)
        raise RuntimeError("broken listener")

    deps = _deps(tmp_path, broken)
    box = create_toolbox(_request(tmp_path, access=Access.WRITE), deps)
    outcome = box.call("write_file", {"path": "a.txt", "content": "data"})
    assert outcome.is_error is False
    assert outcome.text == "wrote a.txt"
    assert (wt / "a.txt").read_text(encoding="utf-8") == "data"
    assert len(raised) == 1
    assert box.call("submit_report", REPORT_OUTPUT).is_error is False


@dataclass
class _Client:
    replies: list[Reply]

    def complete(self, system, messages, tools, model, max_tokens, session_id, timeout_s):
        return self.replies.pop(0)


def test_native_reports_text_and_usage_per_reply(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    seen: list[Progress] = []
    deps = _deps(tmp_path, seen.append)
    replies = [
        Reply(
            raw={}, text="voy a escribir secret",
            tool_calls=[ToolCall(id="c1", name="write_file", arguments={
                "path": "a.txt", "content": "contenido " + "x" * 50,
            })],
            stop="tool_use",
            usage=Usage(input_tokens=11, output_tokens=7, cache_read_tokens=2),
        ),
        Reply(
            raw={}, text="listo",
            tool_calls=[ToolCall(id="c2", name="submit_report", arguments=REPORT_OUTPUT)],
            stop="tool_use",
            usage=Usage(input_tokens=13, output_tokens=5, cache_read_tokens=1),
        ),
    ]
    client = _Client(replies)
    harness = NativeHarness(
        client_for=lambda model: client,
        toolbox_for=lambda request: create_toolbox(request, deps),
        sessions_dir=tmp_path / "state" / "sessions",
        redact=deps.redact,
        progress=seen.append,
    )
    result = harness.run(_request(tmp_path, access=Access.WRITE))
    assert result.status is Status.OK
    assert (wt / "a.txt").read_text(encoding="utf-8").startswith("contenido ")
    assert [event.kind for event in seen] == [
        "text", "usage", "tool", "text", "usage", "tool",
    ]
    assert all(event.session_id == "s1" for event in seen)
    assert seen[0].data == {"text": "voy a escribir [redacted]"}
    assert seen[1].data == {
        "model": "p/m2", "input_tokens": 11, "output_tokens": 7,
        "cache_read_tokens": 2,
    }
    assert seen[2].data["name"] == "write_file"
    assert seen[2].data["args"]["chars"] == len("contenido " + "x" * 50)
    assert seen[3].data == {"text": "listo"}
    assert seen[4].data["input_tokens"] == 13
    assert seen[5].data["name"] == "submit_report"


def test_native_progress_callback_raising_does_not_fail_the_run(tmp_path: Path) -> None:
    wt = _worktree(tmp_path)
    raised: list[Progress] = []

    def broken(event: Progress) -> None:
        raised.append(event)
        raise RuntimeError("broken listener")

    deps = _deps(tmp_path, broken)
    replies = [
        Reply(
            raw={}, text="hola",
            tool_calls=[ToolCall(id="c1", name="write_file", arguments={
                "path": "a.txt", "content": "data",
            })],
            stop="tool_use",
            usage=Usage(input_tokens=3, output_tokens=2),
        ),
        Reply(
            raw={}, text="listo",
            tool_calls=[ToolCall(id="c2", name="submit_report", arguments=REPORT_OUTPUT)],
            stop="tool_use",
            usage=Usage(input_tokens=4, output_tokens=1),
        ),
    ]
    client = _Client(replies)
    harness = NativeHarness(
        client_for=lambda model: client,
        toolbox_for=lambda request: create_toolbox(request, deps),
        sessions_dir=tmp_path / "state" / "sessions",
        redact=deps.redact,
        progress=broken,
    )
    result = harness.run(_request(tmp_path, access=Access.WRITE))
    assert result.status is Status.OK
    assert result.output["summary"] == "done"
    assert (wt / "a.txt").read_text(encoding="utf-8") == "data"
    assert len(raised) >= 6
