"""Tool schemas and dispatch per role access, enforced in code."""
from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import replace
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..contracts import (
    Access,
    CommandResult,
    DiffResult,
    HarnessDeps,
    Output,
    OUTPUT_MODELS,
    Advice,
    Progress,
    RoleRequest,
)
from .errors import scrub_host_paths
from .files import MAX_READ_BYTES, MAX_SEARCH_RESULTS, FileError, Root
from .native import ToolBox, ToolOutcome, ToolSpec

MAX_RESULT_CHARS = 30_000
MAX_PAGE_CHARS = 28_000
MAX_NOTE_CHARS = 500
RECORD_TREE_EVERY_S = 5.0
_EFFECTS = frozenset({"run_command", "write_file", "edit_file", "delete_file"})
_TRUNCATION_MARK = "\n[... truncated ...]\n"

_ACCESS_RANK = {Access.READ: 0, Access.VERIFY: 1, Access.WRITE: 2}
_FINISHING: dict[Output, tuple[str, type[BaseModel]]] = {
    Output.PLAN: ("submit_plan", OUTPUT_MODELS[Output.PLAN]),
    Output.VERDICT: ("submit_verdict", OUTPUT_MODELS[Output.VERDICT]),
    Output.REPORT: ("submit_report", OUTPUT_MODELS[Output.REPORT]),
    Output.REPLY: ("submit_reply", OUTPUT_MODELS[Output.REPLY]),
    Output.PREFLIGHT: ("submit_preflight", OUTPUT_MODELS[Output.PREFLIGHT]),
    Output.DIAGNOSIS: ("submit_diagnosis", OUTPUT_MODELS[Output.DIAGNOSIS]),
    Output.ADVICE: ("submit_advice", OUTPUT_MODELS[Output.ADVICE]),
    Output.SPLIT: ("submit_split", OUTPUT_MODELS[Output.SPLIT]),
}


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReadFileArgs(_Args):
    path: str = Field(min_length=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=MAX_READ_BYTES, ge=0)


class ListDirArgs(_Args):
    path: str = Field(default=".", min_length=1)


class SearchArgs(_Args):
    pattern: str = Field(min_length=1)
    path: str = Field(default=".", min_length=1)
    max_results: int = Field(default=100, ge=1, le=MAX_SEARCH_RESULTS)


class GitDiffArgs(_Args):
    path: str | None = Field(default=None, min_length=1)
    offset: int = Field(default=0, ge=0)


class AppReadArgs(_Args):
    what: Literal["branches", "pipeline", "agent", "skill", "ticket", "diff"]
    id: str | None = Field(default=None, min_length=1)
    offset: int = Field(default=0, ge=0)


class RunCommandArgs(_Args):
    command: str = Field(min_length=1)


class WriteFileArgs(_Args):
    path: str = Field(min_length=1)
    content: str


class EditFileArgs(_Args):
    path: str = Field(min_length=1)
    old: str = Field(min_length=1)
    new: str


class DeleteFileArgs(_Args):
    path: str = Field(min_length=1)


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def _cap_end(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNCATION_MARK):
        return _TRUNCATION_MARK[:limit]
    keep = limit - len(_TRUNCATION_MARK)
    head = (keep + 1) // 2
    tail = keep - head
    return text[:head] + _TRUNCATION_MARK + (text[-tail:] if tail else "")


def _redact_obj(value: Any, redact: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_obj(item, redact) for item in value]
    if isinstance(value, tuple):
        return [_redact_obj(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            (redact(key) if isinstance(key, str) else key): _redact_obj(item, redact)
            for key, item in value.items()
        }
    return value


def _describe(name: str, description: str, model: type[BaseModel], finishing: bool = False) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        input_schema=_schema(model),
        finishing=finishing,
    )


_DESCRIPTIONS: dict[str, tuple[str, type[BaseModel]]] = {
    "read_file": (
        "Read a regular text file inside the worktree. Returns at most about 28k chars per "
        "call; if the header says 'more: call again with offset=N', call read_file again "
        "with that offset to read the next part. Output is cut only at the end on a "
        "character boundary. Binary files are reported, not returned. Symlinks, .git and "
        "paths outside the worktree are refused.",
        ReadFileArgs,
    ),
    "list_dir": (
        "List entries of a directory inside the worktree. Symlinks are shown but never followed.",
        ListDirArgs,
    ),
    "search": (
        "Search files in the worktree with a Python regular expression. Skips .git, symlinks, "
        "binary files and files over 2 MiB; matches each line's first 1000 characters and "
        "caps results. A pathological expression is killed after the search timeout "
        "(10 seconds by default).",
        SearchArgs,
    ),
    "git_diff": (
        "Show the complete changed-file list and diff from the ticket's merge base to the "
        "current snapshot, including untracked files; optional path filters the diff. "
        "Supports offset paging over the full output; when the header says "
        "'more: call again with offset=N', call git_diff again with that offset. Output is "
        "cut only at the end on a character boundary, including a long file list. Says "
        "explicitly when the underlying diff text is truncated. Use this instead of git "
        "commands because git does not work inside run_command.",
        GitDiffArgs,
    ),
    "app_read": (
        "Read the app's own state for this project: branches (optional id is the destination "
        "branch), pipeline/agent/skill by id, ticket or ticket diff by id. Returns JSON "
        "text. Supports offset paging like git_diff; when the header says "
        "'more: call again with offset=N', call app_read again with that offset. Never "
        "returns keys, provider addresses, outside requests, other projects or host paths. "
        "Use it before naming a branch or reading a ticket's plan, stages, question or diff.",
        AppReadArgs,
    ),
    "run_command": (
        "Run a command with /bin/sh -c in the worktree under the sandbox. The environment is "
        "limited to PATH, HOME, LANG, TERM, CI and PYTHONDONTWRITEBYTECODE. A command has a time "
        "limit, so run the tests you need and not a whole slow suite. git does not work "
        "inside commands because the host repository is hidden; use git_diff instead. With "
        "verify access each command starts fresh and all writes are discarded, so do not "
        "rely on files written by an earlier command.",
        RunCommandArgs,
    ),
    "write_file": (
        "Create or replace a file inside the worktree (atomic replace, keeping permissions). "
        "Missing parent directories are created by dirfd. Hard-linked files, symlinks and "
        "paths outside the worktree are refused; .git and .. components are refused.",
        WriteFileArgs,
    ),
    "edit_file": (
        "Replace one exact, uniquely occurring string in a text file inside the worktree, "
        "keeping permissions. Refuses zero or multiple matches, symlinks and binary files.",
        EditFileArgs,
    ),
    "delete_file": (
        "Delete a regular file inside the worktree. Symlinks and directories are refused.",
        DeleteFileArgs,
    ),
}


class _ToolBox:
    def __init__(self, request: RoleRequest, deps: HarnessDeps) -> None:
        self._request = request
        self._deps = deps
        self._root = Root(request.cwd)
        self._finishing_name, self._finishing_model = _FINISHING[request.output]
        self._changed = False
        self._recorded_at = float("-inf")
        self._recent: deque[str] = deque(maxlen=15)

    def close(self) -> None:
        self._root.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _result(
        self,
        text: str,
        *,
        is_error: bool = False,
        finished: dict[str, Any] | None = None,
        note: str | None = None,
        cap_mode: str = "middle",
    ) -> ToolOutcome:
        redacted = self._deps.redact(text)
        clean_text = (
            _cap_end(redacted, MAX_RESULT_CHARS)
            if cap_mode == "end"
            else _cap(redacted, MAX_RESULT_CHARS)
        )
        clean_note = _cap(self._deps.redact(note), MAX_NOTE_CHARS) if note is not None else None
        clean_finished = (
            _redact_obj(finished, self._deps.redact) if finished is not None else None
        )
        return ToolOutcome(
            text=clean_text, is_error=is_error, finished=clean_finished, note=clean_note,
        )

    def _error(self, text: str) -> ToolOutcome:
        return self._result(f"error: {scrub_host_paths(text)}", is_error=True)

    def _allowed_names(self, access: Access) -> list[str]:
        names = ["read_file", "list_dir", "search", "git_diff"]
        if self._deps.app_read is not None:
            names.append("app_read")
        if access in (Access.VERIFY, Access.WRITE):
            names.append("run_command")
        if access is Access.WRITE:
            names += ["write_file", "edit_file", "delete_file"]
        return names

    def specs(self, access: Access, output: Output) -> list[ToolSpec]:
        rank = min(_ACCESS_RANK[self._request.access], _ACCESS_RANK[access])
        effective = next(item for item, value in _ACCESS_RANK.items() if value == rank)
        specs = [
            _describe(name, _DESCRIPTIONS[name][0], _DESCRIPTIONS[name][1])
            for name in self._allowed_names(effective)
        ]
        model = _FINISHING[self._request.output][1]
        description = (
            f"Finish the task with the required {self._request.output.value} output. "
            "Arguments are validated strictly against the role's schema."
        )
        specs.append(_describe(self._finishing_name, description, model, finishing=True))
        return specs

    def _parse(self, name: str, model: type[BaseModel], arguments: dict[str, Any]) -> Any:
        try:
            return model.model_validate(arguments)
        except ValidationError as exc:
            return exc

    def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self._record_tree()         # a long command must not hide what was written before it
        started = time.monotonic()
        outcome = self._dispatch(name, arguments)
        self._report(name, arguments, outcome, started)
        if outcome.note:
            self._recent.append(outcome.note)
        if self._request.access is Access.WRITE and name in _EFFECTS:
            self._changed = True
            self._record_tree()
        return outcome

    def _record_tree(self) -> None:
        """Only between calls: git never looks at the worktree while a command writes in it."""
        if not self._changed or time.monotonic() - self._recorded_at < RECORD_TREE_EVERY_S:
            return
        self._changed = False
        try:
            tree = self._deps.tree(self._request.cwd)
            if tree is not None:
                self._deps.progress(Progress(
                    session_id=self._request.session_id, kind="tree", data={"tree": tree},
                ))
        except Exception:
            pass
        self._recorded_at = time.monotonic()

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        try:
            if not isinstance(arguments, dict):
                return self._error("tool arguments must be a JSON object")
            if name == self._finishing_name:
                return self._finish(arguments)
            allowed = set(self._allowed_names(self._request.access))
            if name not in allowed:
                return self._error(f"tool {name!r} is not available for this role")
            spec = _DESCRIPTIONS.get(name)
            if spec is None:
                return self._error(f"tool {name!r} is not available for this role")
            parsed = self._parse(name, spec[1], arguments)
            if isinstance(parsed, ValidationError):
                return self._error(f"invalid arguments for {name}: {parsed}")
            handler = getattr(self, f"_handle_{name}")
            return handler(parsed)
        except (FileError, OSError) as exc:
            message = str(exc).strip()
            return self._error(message or type(exc).__name__)
        except Exception as exc:
            message = str(exc).strip()
            detail = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
            return self._error(detail)

    def _progress_args(self, name: str, arguments: Any) -> dict[str, Any]:
        raw = dict(arguments) if isinstance(arguments, dict) else {}
        if name == "write_file":
            content = raw.get("content")
            return {
                "path": raw.get("path"),
                "chars": len(content) if isinstance(content, str) else 0,
            }
        if name == "edit_file":
            old = raw.get("old")
            new = raw.get("new")
            return {
                "path": raw.get("path"),
                "old_chars": len(old) if isinstance(old, str) else 0,
                "new_chars": len(new) if isinstance(new, str) else 0,
            }
        return raw

    def _report(
        self, name: str, arguments: Any, outcome: ToolOutcome, started: float,
    ) -> None:
        # Progress is advisory: a broken listener must never change the tool result.
        try:
            data: dict[str, Any] = {
                "name": name,
                "args": self._progress_args(name, arguments),
                "ok": not outcome.is_error,
                "result": outcome.text,
                "ms": max(0, int(round((time.monotonic() - started) * 1000))),
            }
            if outcome.note is not None:
                data["note"] = outcome.note
            self._deps.progress(Progress(
                session_id=self._request.session_id,
                kind="tool",
                data=data,
            ))
        except Exception:
            pass

    def _finish(self, arguments: dict[str, Any]) -> ToolOutcome:
        parsed = self._parse(self._finishing_name, self._finishing_model, arguments)
        if isinstance(parsed, ValidationError):
            return self._error(f"invalid arguments for {self._finishing_name}: {parsed}")
        data = parsed.model_dump(mode="json")
        return self._result(f"{self._finishing_name} accepted", finished=data)

    def _handle_read_file(self, args: ReadFileArgs) -> ToolOutcome:
        result = self._root.read_file(args.path, offset=args.offset, limit=args.limit)
        if result.binary:
            return self._result(
                f"binary file ({result.size} bytes), contents not returned: {args.path}"
            )
        text = result.text or ""
        chunk = text[:MAX_PAGE_CHARS]
        consumed = len(chunk.encode("utf-8"))
        next_offset = args.offset + consumed
        more = next_offset < result.size and consumed > 0
        header = (
            f"{args.path}: {len(chunk)} chars at offset {args.offset} "
            f"of {result.size} bytes"
        )
        if more:
            header += f" [more: call again with offset={next_offset}]"
        return self._result(f"{header}\n{chunk}", cap_mode="end")

    def _handle_list_dir(self, args: ListDirArgs) -> ToolOutcome:
        entries = self._root.list_dir(args.path)
        if not entries:
            return self._result(f"{args.path}: empty directory")
        lines = []
        for entry in entries:
            if entry.kind == "dir":
                lines.append(entry.name + "/")
            elif entry.kind == "file":
                lines.append(entry.name)
            else:
                lines.append(f"{entry.name} ({entry.kind})")
        return self._result(f"{args.path}: {len(entries)} entries\n" + "\n".join(lines))

    def _handle_search(self, args: SearchArgs) -> ToolOutcome:
        result = self._root.search(args.pattern, args.path, max_results=args.max_results)
        if result.error is not None:
            return self._error(result.error)
        if not result.matches:
            text = f"no matches for {args.pattern!r} under {args.path}"
            if result.truncated:
                text += " [search results truncated]"
            return self._result(text)
        lines = [f"{m.path}:{m.line}: {m.text}" for m in result.matches]
        if result.truncated:
            lines.append("[more matches truncated]")
        return self._result("\n".join(lines))

    def _handle_app_read(self, args: AppReadArgs) -> ToolOutcome:
        app_read = self._deps.app_read
        if app_read is None:
            return self._error("app_read is not available for this role")
        payload: dict[str, Any] = {"what": args.what}
        if args.id is not None:
            payload["id"] = args.id
        body = app_read(payload)
        # Hidden before cutting: the model picks the offset, and half a key no longer matches.
        body = self._deps.redact(body if isinstance(body, str) else str(body))
        total = len(body)
        offset = args.offset
        chunk = body[offset:offset + MAX_PAGE_CHARS] if offset < total else ""
        next_offset = offset + len(chunk)
        more = next_offset < total
        label = args.what if args.id is None else f"{args.what} {args.id}"
        header = f"{label}: {len(chunk)} chars at offset {offset} of {total} chars"
        if more:
            header += f" [more: call again with offset={next_offset}]"
        return self._result(f"{header}\n{chunk}", cap_mode="end")

    def _handle_git_diff(self, args: GitDiffArgs) -> ToolOutcome:
        diff = self._deps.diff(self._request.cwd, args.path)
        files = list(diff.files)
        lines = [f"Changed files ({len(files)}):"]
        if files:
            lines.extend(json.dumps(name) for name in files)
        else:
            lines.append("(none)")
        if diff.truncated:
            lines.append("Diff text is truncated; the changed-file list above is complete.")
        lines.append("Diff:")
        lines.append(diff.text if diff.text else "(empty)")
        body = self._deps.redact("\n".join(lines))      # before cutting, as in app_read
        total = len(body)
        offset = args.offset
        chunk = body[offset:offset + MAX_PAGE_CHARS] if offset < total else ""
        next_offset = offset + len(chunk)
        more = next_offset < total
        label = args.path if args.path is not None else "."
        header = f"{label}: {len(chunk)} chars at offset {offset} of {total} chars"
        if more:
            header += f" [more: call again with offset={next_offset}]"
        return self._result(f"{header}\n{chunk}", cap_mode="end")

    def _handle_run_command(self, args: RunCommandArgs) -> ToolOutcome:
        result, advice = self._run(args.command)
        lines = [f"exit_code: {result.exit_code}"]
        if advice is not None:
            lines.append(f"The factory stopped this command before it ended. {advice.summary}")
            if advice.guidance:
                lines.append(f"What to do now: {advice.guidance}")
        if result.timed_out:
            lines.append("timed_out: true")
            lines.append(
                "The command was stopped at the time limit for one command. Do not run it again as it is: run a "
                "smaller part, such as the tests of the files you changed."
            )
        if result.error:
            lines.append(f"error: {result.error}")
        if result.output:
            lines.append("output:")
            lines.append(result.output)
        else:
            lines.append("output: (empty)")
        redacted_command = self._deps.redact(args.command)
        short_command = (
            redacted_command
            if len(redacted_command) <= 200
            else redacted_command[:200] + "..."
        )
        state = (
            "stopped by the factory" if advice is not None
            else "timed out" if result.timed_out else f"exit {result.exit_code}"
        )
        note = f"ran command ({state}): {short_command}"
        outcome = self._result(
            "\n".join(lines),
            is_error=bool(result.error) or result.timed_out or advice is not None,
            note=note,
        )
        if advice is not None and advice.decision == "ask":
            outcome = replace(outcome, stop=self._deps.redact(advice.summary))
        return outcome

    def _run(self, command: str) -> tuple[CommandResult, Advice | None]:
        request, checks, watch = self._request, self._deps.checks, self._deps.watch
        if watch is None or request.access is not Access.WRITE:
            return checks.run(command, request.cwd, request.access, request.timeout_s), None
        return watch.command(request, command, tuple(self._recent), lambda tap: (
            checks.run(command, request.cwd, request.access, request.timeout_s) if tap is None
            else checks.run(command, request.cwd, request.access, request.timeout_s, on_output=tap)
        ))

    def _handle_write_file(self, args: WriteFileArgs) -> ToolOutcome:
        self._root.write_file(args.path, args.content)
        note = f"wrote {len(args.content)} chars to {args.path}"
        return self._result(f"wrote {args.path}", note=note)

    def _handle_edit_file(self, args: EditFileArgs) -> ToolOutcome:
        self._root.edit_file(args.path, args.old, args.new)
        return self._result(f"edited {args.path}", note=f"edited {args.path}")

    def _handle_delete_file(self, args: DeleteFileArgs) -> ToolOutcome:
        self._root.delete_file(args.path)
        return self._result(f"deleted {args.path}", note=f"deleted {args.path}")


def create_toolbox(request: RoleRequest, deps: HarnessDeps) -> ToolBox:
    return _ToolBox(request, deps)
