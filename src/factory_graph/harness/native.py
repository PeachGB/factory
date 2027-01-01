"""The native agent loop: neutral messages, session files and tool execution."""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..contracts import (
    Access,
    Advice,
    Capabilities,
    HarnessDeps,
    ModelRef,
    Output,
    Progress,
    RoleRequest,
    RoleResult,
    Status,
    Usage,
)
from .errors import scrub_host_paths, utf8_safe
from .models import (
    ContextTooLong,
    ModelClient,
    ModelRejected,
    ModelUnavailable,
    NeutralMessage,
    ToolDefinition,
)

SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
MAX_TOKENS = 64_000
COMPACT_AFTER_TOKENS = 150_000
MAX_REMINDERS = 2
MAX_INVALID_FINISHING = 3
REQUEST_TIMEOUT_S = 600
# What a new segment gets of what was already read, so that the agent does not start reading again.
MAX_READS = 120
MAX_READ_CHARS = 300
MAX_READS_CHARS = 12_000
MAX_EXCERPTS = 8
MAX_EXCERPT_CHARS = 1_500
# A role with write access whose context filled up this many times without one changed file is stopped.
MAX_IDLE_COMPACTIONS = 3
_READ_TOOLS = frozenset({"read_file", "list_dir", "search", "app_read"})
INTERRUPTED_TEXT = "interrupted: outcome unknown, inspect the state"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    finishing: bool = False


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool = False
    finished: dict[str, Any] | None = None
    note: str | None = None
    stop: str | None = None         # why the whole run has to end here; a person is asked


class ToolBox(Protocol):
    def specs(self, access: Access, output: Output) -> list[ToolSpec]: ...

    def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


def _redact_value(value: Any, redact: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            (redact(key) if isinstance(key, str) else key): _redact_value(item, redact)
            for key, item in value.items()
        }
    return value


def _excerpt(text: str) -> str:
    if len(text) <= MAX_EXCERPT_CHARS:
        return text
    tail = MAX_EXCERPT_CHARS // 3       # a file is known by its start, a test run by its end
    return f"{text[:MAX_EXCERPT_CHARS - tail]}\n[...]\n{text[-tail:]}"


def _usage_dict(usage: Usage) -> dict[str, int]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
    }


def _usage_from_dict(value: Mapping[str, Any] | None) -> Usage:
    value = value or {}
    return Usage(
        input_tokens=int(value.get("input_tokens", 0) or 0),
        output_tokens=int(value.get("output_tokens", 0) or 0),
        cache_read_tokens=int(value.get("cache_read_tokens", 0) or 0),
    )


def _no_progress(event: Progress) -> None:
    return None


def _no_tree(cwd: Path) -> str | None:
    return None


def _no_advice(request: RoleRequest, done: str) -> Advice | None:
    return None


STOPPED = "stopped by the factory while it was working: "      # a person has to act (watch.py)


def stopped_text(reason: str) -> str:
    return STOPPED + reason


class _UnavailableClient:
    def __init__(self, reason: str, *, permanent: bool = True) -> None:
        self.reason = reason
        self.permanent = permanent

    def complete(
        self,
        system: str,
        messages: Sequence[NeutralMessage],
        tools: Sequence[ToolDefinition],
        model: ModelRef,
        max_tokens: int,
        session_id: str,
        timeout_s: float,
    ) -> Any:
        raise ModelUnavailable(self.reason, permanent=self.permanent)


class NativeHarness:
    name = "native"

    def __init__(
        self,
        client_for: Callable[[ModelRef], ModelClient],
        toolbox_for: Callable[[RoleRequest], ToolBox],
        sessions_dir: Path,
        redact: Callable[[str], str],
        clock: Callable[[], float] = time.monotonic,
        *,
        compact_after_tokens: int | None = None,
        max_tokens: int = MAX_TOKENS,
        progress: Callable[[Progress], None] | None = None,
        request_timeout_s: float = REQUEST_TIMEOUT_S,
        tree: Callable[[Path], str | None] = _no_tree,
        advise: Callable[[RoleRequest, str], Advice | None] = _no_advice,
    ) -> None:
        self.client_for = client_for
        self.toolbox_for = toolbox_for
        self.sessions_dir = Path(sessions_dir)
        self.redact = redact
        self.clock = clock
        self.compact_after_tokens = compact_after_tokens
        self.max_tokens = max_tokens
        self.progress_hook: Callable[[Progress], None] = progress or _no_progress
        self.request_timeout_s = request_timeout_s
        self.tree = tree
        self.advise = advise

    def capabilities(self) -> Capabilities:
        return Capabilities(
            enforces_access=True,
            sandboxed=True,
            resume=True,
            usage=True,
        )

    def run(self, request: RoleRequest) -> RoleResult:
        if not SESSION_ID_RE.fullmatch(request.session_id):
            return RoleResult(
                status=Status.FAILED,
                session_id=request.session_id,
                model=request.model.model,
                error=self.redact("invalid session id: must match [A-Za-z0-9._-]{1,120}"),
            )
        path = self.sessions_dir / f"{request.session_id}.json"
        deadline = self.clock() + request.timeout_s
        try:
            try:
                state = self._load(path)
            except (OSError, ValueError) as exc:
                return RoleResult(
                    status=Status.FAILED,
                    session_id=request.session_id,
                    model=request.model.model,
                    error=self.redact(
                        f"session file error: {type(exc).__name__}: {exc}"
                    ),
                )
            if state is None:
                state = self._new_state(request)
                state["start_tree"] = self._tree(request)
                self._persist(path, state)
            else:
                stored = state.get("result")
                if isinstance(stored, dict) and stored.get("status") != Status.LIMIT.value:
                    return self._result_from_stored(stored)
                if isinstance(stored, dict):
                    state["result"] = None

            self._continue_turns_if_needed(path, state, request)
            active = state["segments"][-1]
            if (active["provider"] != request.model.provider
                    or active["model"] != request.model.model):
                self._start_segment(
                    state, request,
                    f"model changed from {active['provider']}/{active['model']} "
                    f"to {request.model.provider}/{request.model.model}",
                )
                self._persist(path, state)

            try:
                toolbox = self.toolbox_for(request)
                specs = list(toolbox.specs(request.access, request.output))
            except Exception as exc:
                message = str(exc).strip()
                detail = (
                    f"{type(exc).__name__}: {message}"
                    if message else type(exc).__name__
                )
                return self._finish(
                    path, state, request, Status.FAILED,
                    error=f"toolbox error: {detail}",
                )
            tool_defs: list[ToolDefinition] = [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": spec.input_schema,
                }
                for spec in specs
            ]
            finishing_names = {spec.name for spec in specs if spec.finishing}

            if state.get("pending") is not None:
                result = self._complete_pending(
                    path, state, request, toolbox, finishing_names, deadline, resume=True,
                )
                if result is not None:
                    return result
                self._continue_turns_if_needed(path, state, request)

            while True:
                if self.clock() >= deadline:
                    return self._finish(
                        path, state, request, Status.TIMEOUT,
                        error=f"wall clock timeout after {request.timeout_s}s",
                    )
                if state["turns"] >= request.max_turns:
                    return self._finish(
                        path, state, request, Status.TURNS,
                        error=f"max turns exceeded ({request.max_turns})",
                    )
                active = state["segments"][-1]
                threshold = (
                    self.compact_after_tokens
                    if self.compact_after_tokens is not None
                    else COMPACT_AFTER_TOKENS
                )
                if (active["last_input_tokens"] > threshold
                        and active["messages"]):
                    result = self._compact(
                        path, state, request,
                        f"input tokens {active['last_input_tokens']} exceeded "
                        f"compact_after_tokens {threshold}",
                    )
                    if result is not None:
                        return result
                    active = state["segments"][-1]
                remaining = deadline - self.clock()
                if remaining <= 0:
                    return self._finish(
                        path, state, request, Status.TIMEOUT,
                        error=f"wall clock timeout after {request.timeout_s}s",
                    )
                try:
                    client = self.client_for(request.model)
                except Exception as exc:
                    message = str(exc).strip()
                    detail = (
                        f"{type(exc).__name__}: {message}"
                        if message else type(exc).__name__
                    )
                    return self._limit_result(
                        state, request,
                        f"could not create model client: {detail}",
                        permanent=True,
                    )
                state["turns"] += 1
                try:
                    reply = client.complete(
                        self.redact(request.instructions),
                        copy.deepcopy(active["messages"]),
                        copy.deepcopy(tool_defs),
                        request.model,
                        self.max_tokens,
                        request.session_id,
                        min(remaining, self.request_timeout_s),     # with its retries
                    )
                except ContextTooLong as exc:
                    if state["context_failures"] >= 1:
                        return self._finish(
                            path, state, request, Status.FAILED,
                            error=f"context too long twice in a row: {exc}",
                        )
                    state["context_failures"] += 1
                    result = self._compact(path, state, request, f"context too long: {exc}")
                    if result is not None:
                        return result
                    continue
                except ModelUnavailable as exc:
                    state["turns"] -= 1
                    if self.clock() >= deadline:
                        return self._finish(
                            path, state, request, Status.TIMEOUT,
                            error=f"wall clock timeout after {request.timeout_s}s",
                        )
                    return self._limit_result(
                        state, request, str(exc) or "model unavailable",
                        permanent=exc.permanent,
                    )
                except ModelRejected as exc:
                    return self._finish(
                        path, state, request, Status.FAILED,
                        error=str(exc) or "model rejected the request",
                    )
                except Exception as exc:
                    message = str(exc).strip()
                    detail = (
                        f"{type(exc).__name__}: {message}"
                        if message else type(exc).__name__
                    )
                    return self._finish(
                        path, state, request, Status.FAILED,
                        error=detail,
                    )

                state["context_failures"] = 0
                active = state["segments"][-1]
                active["last_input_tokens"] = reply.usage.input_tokens
                self._add_usage(state, reply.usage)
                active["messages"].append({"kind": "assistant", "raw": reply.raw})
                if reply.text:
                    safe_text = utf8_safe(self.redact(reply.text))
                    state["last_texts"].append(safe_text)
                    state["last_texts"] = state["last_texts"][-5:]
                    self._progress(request, "text", {"text": safe_text})
                self._progress(request, "usage", {
                    "model": str(request.model),
                    **_usage_dict(reply.usage),
                })

                if reply.stop == "tool_use" and reply.tool_calls:
                    state["pending"] = {
                        "calls": [
                            {
                                "id": call.id,
                                "name": call.name,
                                "arguments": copy.deepcopy(call.arguments),
                                "invalid": bool(call.invalid),
                            }
                            for call in reply.tool_calls
                        ],
                        "results": [None] * len(reply.tool_calls),
                    }
                    self._persist(path, state)
                    result = self._complete_pending(
                        path, state, request, toolbox, finishing_names, deadline,
                        resume=False,
                    )
                    if result is not None:
                        return result
                    continue

                if reply.stop == "length":
                    if reply.tool_calls:
                        results = [
                            {
                                "id": call.id,
                                "text": "error: response hit max_tokens; "
                                        "tool call was not executed",
                                "is_error": True,
                            }
                            for call in reply.tool_calls
                        ]
                        active["messages"].append({
                            "kind": "tool_results", "results": results,
                        })
                    else:
                        active["messages"].append({
                            "kind": "user",
                            "text": "Your response was cut off by the output token "
                                    "limit. Continue and finish with the required tool.",
                        })
                    self._persist(path, state)
                    continue

                if reply.stop == "refusal":
                    return self._finish(
                        path, state, request, Status.FAILED,
                        error="model refused the request",
                    )

                if state["reminders"] < MAX_REMINDERS:
                    state["reminders"] += 1
                    hint = ", ".join(sorted(finishing_names)) or "a finishing tool"
                    active["messages"].append({
                        "kind": "user",
                        "text": "You have not finished yet. Call the finishing tool "
                                f"({hint}) with valid arguments when done.",
                    })
                    self._persist(path, state)
                    continue
                return self._finish(
                    path, state, request, Status.FAILED,
                    error="model ended without finishing",
                )
        except OSError as exc:
            return RoleResult(
                status=Status.FAILED,
                session_id=request.session_id,
                model=request.model.model,
                error=self.redact(f"session file error: {type(exc).__name__}: {exc}"),
            )

    def _continue_turns_if_needed(
        self, path: Path, state: dict[str, Any], request: RoleRequest,
    ) -> None:
        if (
            state.get("pending") is None
            and state.get("result") is None
            and int(state.get("turns") or 0) >= request.max_turns
        ):
            self._start_segment(state, request, "turn limit continuation")
            state["turns"] = 0
            self._persist(path, state)

    def _progress(
        self, request: RoleRequest, kind: str, data: Mapping[str, Any],
    ) -> None:
        # Progress is advisory: a broken listener must never change the run.
        try:
            self.progress_hook(Progress(
                session_id=request.session_id,
                kind=kind,  # type: ignore[arg-type]
                data=data,
            ))
        except Exception:
            pass

    def _new_state(self, request: RoleRequest) -> dict[str, Any]:
        task = utf8_safe(self.redact(request.task))
        return {
            "version": 1,
            "session_id": request.session_id,
            "task": task,
            "segments": [{
                "provider": request.model.provider,
                "model": request.model.model,
                "effort": request.model.effort,
                "messages": [{"kind": "user", "text": task}],
                "last_input_tokens": 0,
            }],
            "notes": [],
            "reads": [],
            "excerpts": [],
            "last_texts": [],
            "turns": 0,
            "reminders": 0,
            "invalid_finishing": 0,
            "context_failures": 0,
            "usage": _usage_dict(Usage()),
            "pending": None,
            "result": None,
        }

    def _tree(self, request: RoleRequest) -> str | None:
        if request.access is not Access.WRITE:
            return None
        try:
            return self.tree(request.cwd)
        except Exception:
            return None

    def _compact(
        self, path: Path, state: dict[str, Any], request: RoleRequest, reason: str,
    ) -> RoleResult | None:
        """A new segment because the context is full, or the end of a run that only reads.

        The worktree decides, not the tools used: a command can write too. Sessions from before this check, and
        worktrees whose content cannot be told, have no start and are never stopped."""
        idle = 0
        start = state.get("start_tree")
        now = self._tree(request) if start is not None else None
        if now is not None and now != start:
            state["start_tree"] = None          # it wrote: from here on it may read as much as it needs
        elif now is not None:
            idle = state["idle_compactions"] = int(state.get("idle_compactions") or 0) + 1
        if idle >= MAX_IDLE_COMPACTIONS:
            return self._finish(
                path, state, request, Status.FAILED,
                error=f"no progress: the context filled up {idle} times and the agent has not changed any file; "
                      "it only read and searched",
            )
        advice = self.advise(request, "\n".join(self._already_seen(state))) if idle == 1 else None
        if advice is not None and advice.decision == "ask":
            return self._finish(path, state, request, Status.FAILED, error=stopped_text(advice.summary))
        self._start_segment(
            state, request, reason, idle=idle, guidance=advice.guidance if advice is not None else None,
        )
        self._persist(path, state)
        return None

    def _start_segment(
        self, state: dict[str, Any], request: RoleRequest, reason: str, *, idle: int = 0,
        guidance: str | None = None,
    ) -> None:
        state["pending"] = None
        task = self._handoff_task(state, reason, idle, guidance)
        state["segments"].append({
            "provider": request.model.provider,
            "model": request.model.model,
            "effort": request.model.effort,
            "messages": [{"kind": "user", "text": task}],
            "last_input_tokens": 0,
        })

    def _remember(self, state: dict[str, Any], call: Mapping[str, Any], text: str) -> None:
        """Apart from the notes, which are for what cannot be repeated: writes and commands."""
        name = call["name"]
        if name not in _READ_TOOLS and name != "run_command":
            return
        arguments = _redact_value(call.get("arguments") or {}, self.redact)
        what = utf8_safe(
            f"{name} {json.dumps(arguments, ensure_ascii=False, sort_keys=True)}"
        )[:MAX_READ_CHARS]
        if name in _READ_TOOLS:         # a command has its note
            reads = [item for item in state.get("reads") or [] if item != what]
            state["reads"] = [*reads, what][-MAX_READS:]
        excerpts = [item for item in state.get("excerpts") or [] if item["what"] != what]
        state["excerpts"] = [*excerpts, {"what": what, "text": _excerpt(text)}][-MAX_EXCERPTS:]

    @staticmethod
    def _already_seen(state: Mapping[str, Any]) -> list[str]:
        lines = ["Work already done:"]
        notes = state.get("notes") or []
        if notes:
            lines.extend(f"- {note}" for note in notes[-200:])
        else:
            lines.append("- (no recorded file writes or commands)")
        texts = state.get("last_texts") or []
        if texts:
            lines.append("Last assistant text(s):")
            lines.extend(texts[-3:])
        reads: list[str] = []
        room = MAX_READS_CHARS
        for item in reversed(state.get("reads") or []):
            room -= len(item)
            if room < 0:
                break
            reads.append(f"- {item}")
        if reads:
            lines.append("Already read or searched, oldest first:")
            lines.extend(reversed(reads))
        excerpts = state.get("excerpts") or []
        if excerpts:
            lines.append("Latest results, cut short. A file may have changed since:")
            for item in excerpts:
                lines.extend((f"<<< {item['what']}", item["text"], ">>>"))
        if reads or excerpts:
            lines.append(
                "Do not explore the project again. Read again only the part you need for your next step."
            )
        return lines

    def _handoff_task(
        self, state: dict[str, Any], reason: str, idle: int = 0, guidance: str | None = None,
    ) -> str:
        lines = [
            state["task"],
            "",
            f"New segment handoff ({self.redact(reason)}). Earlier history is not included.",
            *self._already_seen(state),
        ]
        if idle:
            lines.append(
                "You have not changed any file yet, and your context is already used up"
                + (" for the second time" if idle == 2 else "")
                + ". Start implementing now: make the first edit with what you know, and read one file at a time "
                "only when an edit needs it."
                + (" If it fills up again without a changed file, the run is stopped."
                   if idle == MAX_IDLE_COMPACTIONS - 1 else "")
            )
        if guidance:
            lines.append(f"Another agent looked at your work so far and suggests: {self.redact(guidance)}")
        lines.append("check git_diff first; do not redo finished work")
        return "\n".join(lines)

    def _complete_pending(
        self,
        path: Path,
        state: dict[str, Any],
        request: RoleRequest,
        toolbox: ToolBox,
        finishing_names: set[str],
        deadline: float,
        *,
        resume: bool,
    ) -> RoleResult | None:
        pending = state["pending"]
        calls = pending["calls"]
        results = pending["results"]
        active = state["segments"][-1]
        mixed = len(calls) > 1
        for index, call in enumerate(calls):
            if results[index] is not None:
                continue
            if resume:
                results[index] = {
                    "id": call["id"],
                    "text": INTERRUPTED_TEXT,
                    "is_error": True,
                    "finished": None,
                    "finishing_error": bool(
                        call["name"] in finishing_names and not mixed
                    ),
                }
                continue
            if self.clock() >= deadline:
                return self._finish(
                    path, state, request, Status.TIMEOUT,
                    error=f"wall clock timeout after {request.timeout_s}s",
                )
            finishing = call["name"] in finishing_names
            if finishing and mixed:
                outcome = ToolOutcome(
                    "call it alone, after you have seen the other results",
                    is_error=True,
                )
            elif call.get("invalid"):
                outcome = ToolOutcome(
                    "error: tool arguments were not valid JSON", is_error=True,
                )
            else:
                try:
                    outcome = toolbox.call(
                        call["name"], copy.deepcopy(call.get("arguments") or {}),
                    )
                except Exception as exc:
                    outcome = ToolOutcome(
                        text=f"tool error: {type(exc).__name__}: {exc}",
                        is_error=True,
                    )
            text = utf8_safe(self.redact(outcome.text or ""))
            if outcome.note:
                state["notes"].append(utf8_safe(self.redact(outcome.note)))
            if not outcome.is_error:
                self._remember(state, call, text)
            finished = None
            if outcome.finished is not None and not outcome.is_error:
                finished = utf8_safe(
                    _redact_value(copy.deepcopy(outcome.finished), self.redact)
                )
            results[index] = {
                "id": call["id"],
                "text": text,
                "is_error": bool(outcome.is_error),
                "finished": finished,
                "finishing_error": bool(
                    outcome.is_error and finishing and not mixed
                ),
            }
            self._persist(path, state)
            if outcome.stop:
                return self._finish(path, state, request, Status.FAILED, error=stopped_text(outcome.stop))

        tool_results: list[dict[str, Any]] = []
        finished_output: dict[str, Any] | None = None
        invalid_now = 0
        for index, call in enumerate(calls):
            item = results[index]
            tool_results.append({
                "id": item["id"],
                "text": item["text"],
                "is_error": bool(item["is_error"]),
            })
            if finished_output is None and item.get("finished") is not None:
                finished_output = item["finished"]
            if item.get("finishing_error"):
                invalid_now += 1
        active = state["segments"][-1]
        active["messages"].append({"kind": "tool_results", "results": tool_results})
        state["invalid_finishing"] = state.get("invalid_finishing", 0) + invalid_now
        state["pending"] = None

        if finished_output is not None:
            return self._finish(path, state, request, Status.OK, output=finished_output)
        if state["invalid_finishing"] >= MAX_INVALID_FINISHING:
            return self._finish(
                path, state, request, Status.FAILED,
                error="too many invalid finishing calls",
            )
        self._persist(path, state)
        return None

    def _add_usage(self, state: dict[str, Any], usage: Usage) -> None:
        total = state["usage"]
        total["input_tokens"] = int(total.get("input_tokens", 0)) + usage.input_tokens
        total["output_tokens"] = int(total.get("output_tokens", 0)) + usage.output_tokens
        total["cache_read_tokens"] = (
            int(total.get("cache_read_tokens", 0)) + usage.cache_read_tokens
        )

    def _limit_result(
        self, state: dict[str, Any], request: RoleRequest, reason: str,
        *, permanent: bool = False,
    ) -> RoleResult:
        texts = state.get("last_texts") or []
        return RoleResult(
            status=Status.LIMIT,
            text=texts[-1] if texts else "",
            session_id=request.session_id,
            usage=_usage_from_dict(state.get("usage")),
            model=request.model.model,
            error=scrub_host_paths(self.redact(reason)),
            permanent=bool(permanent),
        )

    def _finish(
        self,
        path: Path,
        state: dict[str, Any],
        request: RoleRequest,
        status: Status,
        *,
        output: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> RoleResult:
        texts = state.get("last_texts") or []
        text = texts[-1] if texts else ""
        clean_output = (
            utf8_safe(_redact_value(copy.deepcopy(output), self.redact))
            if output is not None else None
        )
        result = RoleResult(
            status=status,
            text=utf8_safe(self.redact(text)) if text else "",
            output=clean_output,
            session_id=request.session_id,
            usage=_usage_from_dict(state.get("usage")),
            model=request.model.model,
            error=(
                scrub_host_paths(self.redact(error))
                if error is not None else None
            ),
        )
        if status not in (Status.LIMIT, Status.TURNS):
            state["result"] = {
                "status": result.status.value,
                "text": result.text,
                "output": result.output,
                "session_id": result.session_id,
                "usage": _usage_dict(result.usage),
                "model": result.model,
                "error": result.error,
            }
            self._persist(path, state)
        return result

    def _result_from_stored(self, data: Mapping[str, Any]) -> RoleResult:
        output = data.get("output")
        return RoleResult(
            status=Status(data["status"]),
            text=str(data.get("text", "")),
            output=output if isinstance(output, dict) else None,
            session_id=data.get("session_id"),
            usage=_usage_from_dict(data.get("usage")),
            model=str(data.get("model", "")),
            error=data.get("error"),
        )

    def _load(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"invalid session file {path.name}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
            raise ValueError(f"invalid session file {path.name}")
        if not data["segments"]:
            raise ValueError(f"invalid session file {path.name}")
        return utf8_safe(data)

    def _persist(self, path: Path, state: dict[str, Any]) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            _redact_value(state, self.redact),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.sessions_dir), prefix=".tmp-", suffix=".json",
        )
        handle = None
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(
                fd, "w", encoding="utf-8", errors="backslashreplace",
            )
            fd = -1
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            os.chmod(path, 0o600)
        except BaseException:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def _provider_max_tokens(
    provider: str, kind: str, settings: Mapping[str, Any],
) -> int:
    value = settings.get("max_output_tokens")
    if value is None:
        return 32_000 if kind == "openai" else 64_000
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(
            f"provider {provider!r}: max_output_tokens must be a positive integer"
        )
    return value


def _provider_request_timeout(provider: str, settings: Mapping[str, Any]) -> int:
    value = settings.get("request_timeout_s", REQUEST_TIMEOUT_S)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"provider {provider!r}: request_timeout_s must be a positive integer")
    return value


def _make_toolbox(request: RoleRequest, deps: HarnessDeps) -> ToolBox:
    from .tools import create_toolbox

    return create_toolbox(request, deps)


def create(provider: str, settings: Mapping[str, Any], deps: HarnessDeps) -> NativeHarness:
    """HarnessFactory for the native harness; API key lookup happens when run."""
    kind = settings.get("kind")
    if kind not in ("anthropic", "openai"):
        raise ValueError(f"provider {provider!r}: kind must be 'anthropic' or 'openai'")
    max_tokens = _provider_max_tokens(provider, kind, settings)
    request_timeout_s = _provider_request_timeout(provider, settings)
    supports_reasoning_effort = settings.get("supports_reasoning_effort", False)
    if type(supports_reasoning_effort) is not bool:
        raise ValueError(
            f"provider {provider!r}: supports_reasoning_effort must be a boolean"
        )
    base_url = settings.get("base_url")
    api_key_env = settings.get("api_key_env")
    credentials = settings.get("credentials")
    session_header = settings.get("session_header")
    cached: dict[str, ModelClient] = {}

    def build_client() -> ModelClient:
        if kind == "anthropic":
            if credentials == "sdk":
                key = deps.secret("ANTHROPIC_API_KEY")
                token = deps.secret("ANTHROPIC_AUTH_TOKEN")
                token_value = None if key else (token or None)
                try:
                    from .models import AnthropicClient
                    if token_value is not None:
                        return AnthropicClient(
                            key or None,
                            auth_token=token_value,
                            base_url=str(base_url) if base_url else None,
                        )
                    return AnthropicClient(
                        key or None,
                        base_url=str(base_url) if base_url else None,
                    )
                except Exception as exc:
                    return _UnavailableClient(
                        f"{provider}: anthropic credentials unavailable: "
                        f"{type(exc).__name__}"
                    )
            if api_key_env:
                key = deps.secret(str(api_key_env))
                if not key:
                    return _UnavailableClient(
                        f"{provider}: API key {api_key_env} is not set"
                    )
                try:
                    from .models import AnthropicClient
                    return AnthropicClient(
                        key, base_url=str(base_url) if base_url else None,
                    )
                except Exception as exc:
                    return _UnavailableClient(
                        f"{provider}: could not create anthropic client: {type(exc).__name__}"
                    )
            return _UnavailableClient(f"{provider}: no API key configured")
        if not api_key_env:
            return _UnavailableClient(f"{provider}: no API key configured")
        key = deps.secret(str(api_key_env))
        if not key:
            return _UnavailableClient(f"{provider}: API key {api_key_env} is not set")
        try:
            from .models import OpenAICompatibleClient
            return OpenAICompatibleClient(
                key,
                base_url=str(base_url) if base_url else None,
                session_header=str(session_header) if session_header else None,
                supports_reasoning_effort=supports_reasoning_effort,
            )
        except Exception as exc:
            return _UnavailableClient(
                f"{provider}: could not create openai client: {type(exc).__name__}"
            )

    def client_for(model: ModelRef) -> ModelClient:
        client = cached.get(model.model)
        if client is not None:
            return client
        built = build_client()
        if not isinstance(built, _UnavailableClient):
            cached[model.model] = built
        return built

    def toolbox_for(request: RoleRequest) -> ToolBox:
        return _make_toolbox(request, deps)

    sessions_dir = Path(deps.state_dir) / "sessions"
    return NativeHarness(
        client_for=client_for,
        toolbox_for=toolbox_for,
        sessions_dir=sessions_dir,
        redact=deps.redact,
        max_tokens=max_tokens,
        progress=deps.progress,
        request_timeout_s=request_timeout_s,
        tree=deps.tree,
        advise=deps.watch.idle if deps.watch is not None else _no_advice,
    )
