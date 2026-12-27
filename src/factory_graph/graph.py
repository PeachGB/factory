"""LangGraph workflow for one ticket: plan, build, check, verify, integrate."""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .contracts import (
    OUTPUT_MODELS,
    Access,
    Checks,
    FollowUps,
    Harness,
    ModelRef,
    Output,
    RoleRequest,
    RoleResult,
    Status,
    Verdict,
    Workspace,
    WorkspaceError,
    WorkspaceInfo,
    WorktreeRepairable,
)

def _disable_tracing() -> None:
    # Tracing would upload prompts, diffs and state. Always off inside the worker process.
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING"] = "false"


_disable_tracing()

RECURSION_LIMIT = 500
SYNC_MOVED_MAX = 5
TREE_CHANGED_QUESTION = (
    "A read-only/verify role changed the worktree snapshot; enforcement may have failed. "
    "The tree was left as found. Suggested answer: retry."
)


class ProvidersUnavailable(RuntimeError):
    """Every model for a role is unavailable now (harness returned LIMIT)."""

    def __init__(self, reason: str, *, permanent: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.permanent = bool(permanent)


@dataclass(frozen=True)
class RoleSettings:
    access: Access
    output: Output
    timeout_s: int = 3600
    max_turns: int = 150


class RoleLike(Protocol):
    access: Access
    output: Output
    timeout_s: int
    max_turns: int


class LimitsLike(Protocol):
    build_rounds: int
    conflict_rounds: int
    max_diff_chars: int


def _identity_redact(text: str) -> str:
    return text


@dataclass(frozen=True)
class GraphDeps:
    harness_for: Callable[[str], Harness]
    model_for: Callable[[str], ModelRef]
    prompt_for: Callable[[str], str]
    workspace: Workspace
    checks: Checks
    follow_ups: FollowUps
    limits: LimitsLike
    check_timeout_s: int
    roles: Mapping[str, RoleLike]
    redact: Callable[[str], str] = _identity_redact


class GraphState(TypedDict, total=False):
    ticket_id: str
    generation: int
    title: str
    details: str
    repo: str
    checks: list[str]
    round: int
    conflict_round: int
    round_limit: int | None
    conflict_limit: int | None
    moved_rounds: int
    ws_path: str | None
    ws_branch: str | None
    ws_base: str | None
    tree: str | None
    checked_tree: str | None
    approved_tree: str | None
    plan: dict[str, Any] | None
    plan_guidance: list[str]
    feedback: list[str]
    notes: dict[str, list[str]]
    reports: dict[str, dict[str, Any]]
    verdicts: dict[str, dict[str, Any]]
    attempts: dict[str, int]
    invalid: dict[str, int]
    checks_mode: str | None
    checks_result: dict[str, Any] | None
    large_diff_consent_tree: str | None
    worktree_repair: bool
    result_notes: list[str]
    follow_ups: list[dict[str, Any]]
    runs: list[dict[str, Any]]
    ask: dict[str, Any] | None
    resume_to: str | None
    integrated_sha: str | None
    failed_reason: str | None
    commit_sha: str | None
    commit_error: str | None
    commit_refusals: int
    sync_route: str | None
    integrate_route: str | None
    last: dict[str, Any] | None
    finished: bool
    result: dict[str, Any] | None


def initial_state(
    ticket_id: str,
    generation: int,
    title: str,
    details: str,
    repo: str | Path,
    checks: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    return {
        "ticket_id": str(ticket_id),
        "generation": int(generation),
        "title": str(title),
        "details": str(details),
        "repo": str(repo),
        "checks": [str(c) for c in checks],
        "round": 0,
        "conflict_round": 0,
        "round_limit": None,
        "conflict_limit": None,
        "moved_rounds": 0,
        "ws_path": None,
        "ws_branch": None,
        "ws_base": None,
        "tree": None,
        "checked_tree": None,
        "approved_tree": None,
        "plan": None,
        "plan_guidance": [],
        "feedback": [],
        "notes": {},
        "reports": {},
        "verdicts": {},
        "attempts": {},
        "invalid": {},
        "checks_mode": None,
        "checks_result": None,
        "large_diff_consent_tree": None,
        "worktree_repair": False,
        "result_notes": [],
        "follow_ups": [],
        "runs": [],
        "ask": None,
        "resume_to": None,
        "integrated_sha": None,
        "failed_reason": None,
        "commit_sha": None,
        "commit_error": None,
        "commit_refusals": 0,
        "sync_route": None,
        "integrate_route": None,
        "last": None,
        "finished": False,
        "result": None,
    }


def thread_config(ticket_id: str, generation: int) -> dict[str, Any]:
    return {
        "configurable": {"thread_id": f"{ticket_id}:{generation}"},
        "recursion_limit": RECURSION_LIMIT,
    }


def pending_question(snapshot: Any) -> dict[str, Any] | None:
    interrupts = getattr(snapshot, "interrupts", None) or ()
    if not interrupts:
        return None
    first = interrupts[0]
    value = first.value if isinstance(first.value, dict) else {}
    return {
        "interrupt_id": str(first.id),
        "kind": str(value.get("kind", "")),
        "question": str(value.get("question", "")),
        "context": value.get("context") if isinstance(value.get("context"), dict) else {},
    }


def outcome(state: Mapping[str, Any] | None) -> tuple[str, str] | None:
    if not state:
        return None
    sha = state.get("integrated_sha")
    if sha:
        return ("integrated", str(sha))
    reason = state.get("failed_reason")
    if reason:
        return ("failed", str(reason))
    return None


def _after_side_effects(node: str) -> None:
    """Test seam: called after a node's side effects and before its state is saved."""


# --- pure helpers -----------------------------------------------------------

def _ws(state: Mapping[str, Any]) -> WorkspaceInfo:
    return WorkspaceInfo(
        path=Path(str(state["ws_path"])),
        branch=str(state["ws_branch"]),
        base_sha=str(state["ws_base"]),
    )


def _session_id(state: Mapping[str, Any], role: str, key: str) -> str:
    attempt = int((state.get("attempts") or {}).get(role, 0))
    return f"{state['ticket_id']}-g{state['generation']}-{role}-{key}-{attempt}"


def _bumped_attempts(state: Mapping[str, Any], role: str) -> dict[str, int]:
    attempts = dict(state.get("attempts") or {})
    attempts[role] = int(attempts.get(role, 0)) + 1
    return attempts


def _plan_roles(state: Mapping[str, Any]) -> set[str]:
    plan = state.get("plan") or {}
    return {str(r) for r in (plan.get("roles") or [])}


def _is_accept(verdict: dict[str, Any]) -> bool:
    try:
        return Verdict.model_validate(verdict).is_accept()
    except ValueError:
        return False


def _parse_output(result: RoleResult, output: Output) -> dict[str, Any] | None:
    if result.status is not Status.OK or result.output is None:
        return None
    model = OUTPUT_MODELS[output]
    try:
        parsed = model.model_validate(result.output).model_dump(mode="json")
    except ValueError:
        return None
    if output is Output.PLAN:
        message = parsed.get("commit_message")
        if (
            not isinstance(message, str)
            or not message.strip()
            or "\x00" in message
            or len(message) > 5000
        ):
            return None
    return parsed


def _ticket_text(state: Mapping[str, Any]) -> str:
    details = str(state.get("details") or "").strip()
    head = f"Ticket {state['ticket_id']}: {state['title']}"
    return f"{head}\n\n{details}" if details else head


def _plan_text(plan: Mapping[str, Any] | None) -> str:
    if not plan:
        return "No plan."
    criteria = "\n".join(f"- {c}" for c in (plan.get("acceptance_criteria") or []))
    return (
        f"Summary: {plan.get('summary', '')}\n"
        f"Acceptance criteria:\n{criteria}\n"
        f"Build task: {plan.get('build_task', '')}\n"
        f"Commit message: {plan.get('commit_message', '')}"
    )


def _indent_continuations(text: Any, prefix: str) -> str:
    return str(text).replace("\n", "\n" + prefix)


def _join_notes(state: Mapping[str, Any], role: str, heading: str) -> str:
    notes = list((state.get("notes") or {}).get(role, []))
    if not notes:
        return ""
    entries = "\n".join(
        "- " + _indent_continuations(note, "  ") for note in notes
    )
    return f"{heading}:\n{entries}\n\n"


def _feedback_text(state: Mapping[str, Any], heading: str = "Feedback") -> str:
    feedback = list(state.get("feedback") or [])
    if not feedback:
        return ""
    entries = "\n".join(
        f"{i + 1}. " + _indent_continuations(item, "   ")
        for i, item in enumerate(feedback)
    )
    return f"{heading}:\n{entries}\n\n"


def _last_feedback(state: Mapping[str, Any], limit: int = 1500) -> str:
    feedback = list(state.get("feedback") or [])
    if not feedback:
        return ""
    return str(feedback[-1])[:limit]


def _head_tail(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n...[output truncated]...\n" + text[-half:]


def _format_check_result(checks: Mapping[str, Any], timeout_s: int | None = None) -> str:
    configured = [str(c) for c in (checks.get("configured") or [])]
    lines: list[str] = []
    if len(configured) == 1:
        lines.append("Command: " + configured[0])
    elif configured:
        lines.append("Commands:")
        lines.extend(f"- {command}" for command in configured)
    if "exit_code" in checks:
        lines.append(f"Exit code: {checks.get('exit_code')}")
    if checks.get("timed_out"):
        if timeout_s is None:
            lines.append("timed out")
        else:
            lines.append(f"timed out after {int(timeout_s)} s")
    out = _head_tail(str(checks.get("output") or ""))
    indented = "\n".join("    " + line for line in out.splitlines())
    lines.append("Output (head and tail):")
    lines.append(indented)
    return "\n".join(lines)


def _checks_text(state: Mapping[str, Any]) -> str:
    checks = state.get("checks_result") or {}
    configured = checks.get("configured") or list(state.get("checks") or [])
    if not configured:
        return "Checks: no checks configured; this code has not been run through configured checks."
    verdict = "passed" if checks.get("passed") else "failed"
    timeout_s = checks.get("timeout_s")
    detail = _format_check_result(
        checks, int(timeout_s) if isinstance(timeout_s, int) else None
    )
    return f"Checks ({verdict}):\n{detail}"


def _quoted_names(names: Any) -> str:
    return ", ".join(json.dumps(str(name)) for name in names)


def _files_text(deps: GraphDeps, ws: WorkspaceInfo, state: Mapping[str, Any]) -> str:
    diff = deps.workspace.diff(ws, max_chars=deps.limits.max_diff_chars)
    files = list(diff.files)
    if not files:
        return "Changed files: none"
    return "Changed files (full list):\n" + "\n".join(
        f"- {json.dumps(str(f))}" for f in files
    )


def _format_findings(role: str, verdict: Mapping[str, Any]) -> str:
    lines = [f"{role} rejected the work: {verdict.get('summary', '')}"]
    for f in verdict.get("findings") or []:
        lines.append(
            f"- [{f.get('severity')}] {f.get('where')}: {f.get('problem')} (fix: {f.get('fix')})"
        )
    return "\n".join(lines)


def _add_followups(
    deps: GraphDeps,
    state: Mapping[str, Any],
    session_id: str,
    output: Mapping[str, Any],
) -> list[dict[str, Any]]:
    records = [dict(r) for r in (state.get("follow_ups") or [])]
    seen = {r.get("key") for r in records}
    for i, item in enumerate(output.get("follow_ups") or []):
        key = f"{session_id}#{i}"
        if key in seen:
            continue
        title = str(item.get("title", ""))
        details = str(item.get("details", ""))
        try:
            ticket = deps.follow_ups.add(str(state["ticket_id"]), key, title, details)
            queued = True
        except ValueError:
            ticket = None
            queued = False
        records.append({
            "key": key,
            "title": title,
            "details": details,
            "ticket_id": str(ticket) if ticket is not None else None,
            "queued": queued,
        })
        seen.add(key)
    return records


def _ask_payload(kind: str, question: str, context: dict[str, Any]) -> dict[str, Any]:
    return {"kind": kind, "question": question, "context": context}


def _ask_update(resume_to: str, payload: dict[str, Any], **extra: Any) -> dict[str, Any]:
    updates: dict[str, Any] = {
        "ask": payload,
        "resume_to": resume_to,
        "last": extra.pop("last", {"node": "ask_request", "kind": payload["kind"]}),
    }
    updates.update(extra)
    return updates


PRE_REPORT_ROLES = ("product", "architect", "design")


def _reports_text(
    state: Mapping[str, Any], roles: tuple[str, ...], heading: str = "Reports"
) -> str:
    reports = state.get("reports") or {}
    blocks: list[str] = []
    for role in roles:
        entry = reports.get(role)
        if not isinstance(entry, dict):
            continue
        report = entry.get("report")
        if report is None:
            continue
        blocks.append(f"{role} report:\n{json.dumps(report, indent=2, sort_keys=True)}")
    if not blocks:
        return ""
    return f"{heading}:\n" + "\n\n".join(blocks) + "\n\n"


def _workspace_error_updates(
    node: str,
    state: Mapping[str, Any],
    exc: WorkspaceError,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    text = redact(str(exc))
    payload = _ask_payload(
        "workspace_error",
        f"Workspace error in {node}: {json.dumps(text)}. Suggested answer: retry or abandon.",
        {"node": node, "error": text},
    )
    return _ask_update(
        node, payload, last={"node": node, "kind": "workspace_error"}
    )


def _worktree_repair_updates(
    state: Mapping[str, Any],
    exc: WorktreeRepairable,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    feedback = list(state.get("feedback") or [])
    feedback.append(
        "Worktree needs repair: " + json.dumps(redact(str(exc)))
    )
    return {
        "feedback": feedback,
        "checks_result": None,
        "checks_mode": "review",
        "worktree_repair": True,
        "ask": None,
        "resume_to": None,
        "last": {"node": "worktree", "kind": "repairable"},
    }


def _next_pre(state: Mapping[str, Any], current: str | None) -> str:
    roles = _plan_roles(state)
    order = ("product", "architect", "design")
    start = 0 if current is None else order.index(current) + 1
    for role in order[start:]:
        if role in roles:
            return role
    return "build"


def _next_verifier(state: Mapping[str, Any]) -> str:
    roles = _plan_roles(state)
    tree = state.get("tree")
    verdicts = state.get("verdicts") or {}
    reports = state.get("reports") or {}
    for role in ("qa", "security", "release", "review"):
        if role != "review" and role not in roles:
            continue
        if role == "release":
            entry = reports.get("release")
            if entry and entry.get("tree") == tree:
                continue
        else:
            entry = verdicts.get(role)
            if entry and entry.get("tree") == tree and _is_accept(entry.get("verdict") or {}):
                continue
        return role
    return "commit"


# --- routing ----------------------------------------------------------------

def _route_after_prepare(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    return "build" if state.get("worktree_repair") else "plan"


def _route_after_plan(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return _next_pre(state, None)


def _route_after_pre(state: GraphState, role: str) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return _next_pre(state, role)


def _route_after_build(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return "checks"


def _route_after_checks(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    result = state.get("checks_result") or {}
    if not result.get("passed"):
        return "build"
    if state.get("checks_mode") == "merge":
        if list(state.get("checks") or []):
            return "integrate"
        return _next_verifier(state)
    return _next_verifier(state)


def _route_after_verifier(state: GraphState, role: str) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    last = state.get("last") or {}
    if last.get("role") == role:
        if last.get("kind") == "invalid":
            return role
        if last.get("kind") == "reject":
            return "build"
    return _next_verifier(state)


def _route_after_commit(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return "checks" if state.get("commit_error") else "sync"


def _route_after_sync(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return str(state.get("sync_route") or "integrate")


def _route_after_integrate(state: GraphState) -> str:
    if state.get("ask"):
        return "ask"
    if state.get("worktree_repair"):
        return "build"
    return str(state.get("integrate_route") or "finish")


def _route_after_ask(state: GraphState) -> str:
    if state.get("failed_reason"):
        return "finish"
    return str(state.get("resume_to") or "finish")


# --- shared role execution --------------------------------------------------

def _redact_value(redact: Callable[[str], str], value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(redact, item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(redact, item) for key, item in value.items()}
    return value


def _redact_result(deps: GraphDeps, result: RoleResult) -> RoleResult:
    redact = deps.redact
    return RoleResult(
        status=result.status,
        text=redact(str(result.text or "")),
        output=None if result.output is None else _redact_value(redact, result.output),
        session_id=result.session_id,
        usage=result.usage,
        model=redact(str(result.model or "")),
        error=None if result.error is None else redact(str(result.error)),
        permanent=bool(getattr(result, "permanent", False)),
        handovers=tuple(redact(str(h)) for h in (result.handovers or ())),
    )


def _run_role(
    deps: GraphDeps,
    state: Mapping[str, Any],
    role: str,
    key: str,
    task: str,
) -> tuple[RoleRequest, RoleResult, str | None, str | None, str]:
    settings = deps.roles[role]
    session_id = _session_id(state, role, key)
    request = RoleRequest(
        ticket_id=str(state["ticket_id"]),
        role=role,
        instructions=deps.prompt_for(role),
        task=task,
        cwd=Path(str(state["ws_path"])),
        access=settings.access,
        output=settings.output,
        session_id=session_id,
        model=deps.model_for(role),
        timeout_s=int(settings.timeout_s),
        max_turns=int(settings.max_turns),
    )
    ws = _ws(state)
    before: str | None = None
    if settings.access is not Access.WRITE:
        before = deps.workspace.snapshot(ws)
    result = _redact_result(deps, deps.harness_for(role).run(request))
    after: str | None = None
    if before is not None:
        after = deps.workspace.snapshot(ws)
    if result.status is Status.LIMIT and (before is None or after == before):
        parts = [str(h) for h in (result.handovers or ()) if str(h)]
        if result.error:
            error_text = str(result.error)
            parts.append(f"{result.model}: {error_text}" if result.model else error_text)
        elif result.text:
            parts.append(str(result.text))
        if not parts:
            parts.append(f"{role} unavailable")
        reason = deps.redact("; ".join(parts))
        raise ProvidersUnavailable(reason, permanent=bool(getattr(result, "permanent", False)))
    return request, result, before, after, session_id


def _run_entry(request: RoleRequest, result: RoleResult) -> dict[str, Any]:
    usage = result.usage
    return {
        "role": request.role,
        "session_id": request.session_id,
        "status": result.status.value if isinstance(result.status, Status) else str(result.status),
        "model": str(result.model or ""),
        "handovers": [str(h) for h in (result.handovers or ())],
        "usage": {
            "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
            "cache_read_tokens": int(getattr(usage, "cache_read_tokens", 0) or 0),
        },
    }


def _append_run(state: Mapping[str, Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    runs = [dict(r) for r in (state.get("runs") or [])]
    session_id = run.get("session_id")
    if any(r.get("session_id") == session_id for r in runs):
        return runs
    runs.append(dict(run))
    return runs


def _role_failed_updates(
    state: Mapping[str, Any],
    role: str,
    result: RoleResult,
    message: str | None = None,
    *,
    run: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    attempts = _bumped_attempts(state, role)
    status = "TIMEOUT" if result.status is Status.TIMEOUT else "FAILED"
    error = message or result.error or result.text or "no result"
    question = (
        f"{role} {status}: {error[:1000]}. Suggested answer: retry "
        "(runs again in a fresh session) or abandon."
    )
    context: dict[str, Any] = {"role": role, "status": status, "error": error[:2000]}
    if run is not None:
        context["run"] = run
    payload = _ask_payload("retry", question, context)
    extra: dict[str, Any] = {
        "attempts": attempts,
        "last": {"role": role, "kind": "failed"},
    }
    if runs is not None:
        extra["runs"] = runs
    return _ask_update("plan" if role == "lead" else role, payload, **extra)


def _tree_changed_updates(
    state: Mapping[str, Any],
    role: str,
    updates: dict[str, Any],
    before: str | None,
    after: str | None,
) -> dict[str, Any]:
    payload = _ask_payload(
        "tree_changed",
        TREE_CHANGED_QUESTION,
        {"role": role, "tree_before": before, "tree_after": after},
    )
    if role == "lead":
        resume_to = "plan"
    elif role in PRE_REPORT_ROLES:
        resume_to = role
    else:
        resume_to = "checks"
    result = dict(updates)
    result.update({
        "ask": payload,
        "resume_to": resume_to,
        "last": {"role": role, "kind": "tree_changed"},
    })
    if resume_to == "checks":
        result.update({
            "checks_mode": "review",
            "verdicts": {},
            "approved_tree": None,
        })
    return result


def _tree_changed(before: str | None, after: str | None) -> bool:
    return before is not None and after is not None and before != after


# --- nodes ------------------------------------------------------------------

def _prepare(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    info = deps.workspace.prepare(str(state["ticket_id"]), str(state["title"]), Path(str(state["repo"])))
    round_limit = state.get("round_limit")
    conflict_limit = state.get("conflict_limit")
    return {
        "ws_path": str(info.path),
        "ws_branch": str(info.branch),
        "ws_base": str(info.base_sha),
        "round_limit": int(deps.limits.build_rounds) if round_limit is None else int(round_limit),
        "conflict_limit": (
            int(deps.limits.conflict_rounds) if conflict_limit is None else int(conflict_limit)
        ),
        "last": {"node": "prepare", "kind": "ok"},
    }


def _plan_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    guidance = list(state.get("plan_guidance") or [])
    guidance_block = ""
    if guidance:
        guidance_block = "User guidance:\n" + "\n".join(f"- {g}" for g in guidance) + "\n\n"
    task = (
        _ticket_text(state)
        + "\n\n"
        + guidance_block
        + _join_notes(state, "lead", "Notes")
        + "Produce a plan. Ask a question only when a human decision is required first."
    )
    request, result, before, after, session_id = _run_role(deps, state, "lead", str(state.get("round") or 0), task)
    run = _run_entry(request, result)
    runs = _append_run(state, run)
    if _tree_changed(before, after):
        return _tree_changed_updates(
            state,
            "lead",
            {"attempts": _bumped_attempts(state, "lead"), "runs": runs},
            before,
            after,
        )
    if result.status is not Status.OK:
        return _role_failed_updates(state, "lead", result, run=run, runs=runs)
    plan = _parse_output(result, Output.PLAN)
    if plan is None:
        return _role_failed_updates(
            state, "lead", result, "lead returned an invalid or missing plan", run=run, runs=runs
        )
    follow_ups = _add_followups(deps, state, session_id, plan)
    attempts = _bumped_attempts(state, "lead")
    question = plan.get("question")
    if question:
        payload = _ask_payload(
            "question",
            str(question),
            {"ticket_id": state["ticket_id"], "plan_summary": plan.get("summary", "")},
        )
        return _ask_update(
            "plan",
            payload,
            plan=plan,
            attempts=attempts,
            follow_ups=follow_ups,
            runs=runs,
            last={"role": "lead", "kind": "question"},
        )
    return {
        "plan": plan,
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "last": {"role": "lead", "kind": "ok"},
    }


def _report_node(deps: GraphDeps, state: GraphState, role: str, key: str) -> dict[str, Any]:
    task = (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(state.get("plan"))
        + "\n\n"
        + _join_notes(state, role, "Notes")
        + "Produce your report."
    )
    request, result, before, after, session_id = _run_role(deps, state, role, key, task)
    run = _run_entry(request, result)
    runs = _append_run(state, run)
    if _tree_changed(before, after):
        return _tree_changed_updates(
            state,
            role,
            {"attempts": _bumped_attempts(state, role), "runs": runs},
            before,
            after,
        )
    if result.status is not Status.OK:
        return _role_failed_updates(state, role, result, run=run, runs=runs)
    report = _parse_output(result, deps.roles[role].output)
    if report is None:
        return _role_failed_updates(
            state,
            role,
            result,
            f"{role} returned an invalid or missing report",
            run=run,
            runs=runs,
        )
    attempts = _bumped_attempts(state, role)
    follow_ups = _add_followups(deps, state, session_id, report)
    reports = {k: dict(v) for k, v in (state.get("reports") or {}).items()}
    reports[role] = {"tree": before, "report": report}
    return {
        "reports": reports,
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "last": {"role": role, "kind": "ok"},
    }


def _product_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _report_node(deps, state, "product", str(state.get("round") or 0))


def _architect_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _report_node(deps, state, "architect", str(state.get("round") or 0))


def _design_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _report_node(deps, state, "design", str(state.get("round") or 0))


def _release_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    tree = str(state.get("tree") or "")
    task = (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(state.get("plan"))
        + "\n\n"
        + _checks_text(state)
        + "\n\n"
        + _files_text(deps, _ws(state), state)
        + "\n\n"
        + _reports_text(state, PRE_REPORT_ROLES)
        + _feedback_text(state)
        + _join_notes(state, "release", "Notes")
        + "Produce your release report."
    )
    return _report_via_task(deps, state, "release", tree[:12], task)


def _report_via_task(deps: GraphDeps, state: GraphState, role: str, key: str, task: str) -> dict[str, Any]:
    expected_tree = state.get("tree")
    request, result, before, after, session_id = _run_role(deps, state, role, key, task)
    run = _run_entry(request, result)
    runs = _append_run(state, run)
    if before != expected_tree or _tree_changed(before, after):
        return _tree_changed_updates(
            state,
            role,
            {"attempts": _bumped_attempts(state, role), "runs": runs},
            before,
            after,
        )
    if result.status is not Status.OK:
        return _role_failed_updates(state, role, result, run=run, runs=runs)
    report = _parse_output(result, deps.roles[role].output)
    if report is None:
        return _role_failed_updates(
            state,
            role,
            result,
            f"{role} returned an invalid or missing report",
            run=run,
            runs=runs,
        )
    attempts = _bumped_attempts(state, role)
    follow_ups = _add_followups(deps, state, session_id, report)
    reports = {k: dict(v) for k, v in (state.get("reports") or {}).items()}
    reports[role] = {"tree": expected_tree, "report": report}
    return {
        "reports": reports,
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "last": {"role": role, "kind": "ok"},
    }


def _build_task(deps: GraphDeps, state: GraphState) -> str:
    plan = state.get("plan") or {}
    return (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(plan)
        + "\n\n"
        + _reports_text(state, PRE_REPORT_ROLES, "Reports from product, architect and design")
        + _feedback_text(state, "Feedback from earlier rounds")
        + _join_notes(state, "build", "Notes")
        + "Check git_diff first; the worktree may hold partial work. Do not redo finished work. "
        "Do not commit; make the changes in the worktree."
    )


def _build_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    new_round = int(state.get("round") or 0) + 1
    round_limit = int(state.get("round_limit") or deps.limits.build_rounds)
    if new_round > round_limit:
        last = _last_feedback(state)
        last_line = f" Last feedback: {last}" if last else ""
        payload = _ask_payload(
            "round_limit",
            f"Build round limit reached ({round_limit}).{last_line} "
            "Answer with guidance to grant another set of rounds, or 'abandon'.",
            {"round": new_round, "limit": round_limit, "last_feedback": last},
        )
        return _ask_update("build", payload, round=new_round, last={"role": "build", "kind": "limit"})

    reports = {
        k: dict(v) for k, v in (state.get("reports") or {}).items()
        if k in ("product", "architect", "design")
    }
    base_updates: dict[str, Any] = {
        "round": new_round,
        "verdicts": {},
        "reports": reports,
        "approved_tree": None,
        "checks_mode": "review",
        "commit_error": None,
        "commit_refusals": 0,
        "worktree_repair": False,
    }
    task = _build_task(deps, state)
    request, result, _before, _after, session_id = _run_role(
        deps, state, "build", str(new_round), task
    )
    run = _run_entry(request, result)
    runs = _append_run(state, run)
    if result.status is not Status.OK:
        updates = _role_failed_updates(state, "build", result, run=run, runs=runs)
        updates.update(base_updates)
        return updates
    report = _parse_output(result, Output.REPORT)
    if report is None:
        updates = _role_failed_updates(
            state,
            "build",
            result,
            "build returned an invalid or missing report",
            run=run,
            runs=runs,
        )
        updates.update(base_updates)
        return updates
    attempts = _bumped_attempts(state, "build")
    follow_ups = _add_followups(deps, state, session_id, report)
    updates = dict(base_updates)
    updates.update({
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "last": {"role": "build", "kind": "ok"},
    })
    return updates


def _checks_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    ws = _ws(state)
    limits = deps.limits
    tree = deps.workspace.snapshot(ws)
    diff = deps.workspace.diff(ws, max_chars=int(limits.max_diff_chars))
    if not diff.files:
        payload = _ask_payload(
            "no_changes",
            "No changed files: nothing to land. Add a change and answer, or 'abandon'.",
            {"ticket_id": state["ticket_id"]},
        )
        return _ask_update("build", payload, last={"node": "checks", "kind": "no_changes"})
    over_limit = bool(diff.truncated) or len(diff.text) > int(limits.max_diff_chars)
    if over_limit and state.get("large_diff_consent_tree") != tree:
        payload = _ask_payload(
            "diff_too_large",
            f"Diff exceeds {limits.max_diff_chars} characters ({len(diff.text)} chars, "
            f"truncated={bool(diff.truncated)}). Reply to consent to review this large diff, or 'abandon'.",
            {
                "tree": tree,
                "files": list(diff.files),
                "chars": len(diff.text),
                "limit": int(limits.max_diff_chars),
                "truncated": bool(diff.truncated),
            },
        )
        return _ask_update("checks", payload, last={"node": "checks", "kind": "diff_too_large"})

    configured = [str(c) for c in (state.get("checks") or [])]
    if not configured:
        checks_result = {
            "configured": [],
            "passed": True,
            "output": "",
            "exit_code": 0,
            "timed_out": False,
            "timeout_s": int(deps.check_timeout_s),
            "note": "no checks configured",
        }
        passed = True
    else:
        script = "set -e\n" + "".join(f"(\n{command}\n)\n" for command in configured)
        with deps.workspace.export(ws, tree) as exported:
            command_result = deps.checks.run(
                script, Path(exported), Access.WRITE, int(deps.check_timeout_s)
            )
        raw_output = deps.redact(str(command_result.output or ""))
        raw_error = deps.redact(str(command_result.error or ""))
        if command_result.exit_code is None and not command_result.timed_out:
            error = raw_error or raw_output or "unknown error"
            payload = _ask_payload(
                "check_unavailable",
                f"Checks could not start: {json.dumps(error[:1000])}. Suggested answer: retry.",
                {
                    "commands": configured,
                    "error": error[:2000],
                    "output": raw_output[:2000],
                },
            )
            return _ask_update("checks", payload, last={"node": "checks", "kind": "check_unavailable"})
        passed = command_result.exit_code == 0 and not command_result.timed_out
        output = raw_output or raw_error
        checks_result = {
            "configured": configured,
            "passed": bool(passed),
            "output": output,
            "exit_code": command_result.exit_code,
            "timed_out": bool(command_result.timed_out),
            "timeout_s": int(deps.check_timeout_s),
            "note": "",
        }

    updates: dict[str, Any] = {
        "tree": tree,
        "checked_tree": tree,
        "checks_result": checks_result,
        "ask": None,
        "resume_to": None,
        "last": {"node": "checks", "kind": "passed" if passed else "failed"},
    }
    if passed and state.get("checks_mode") == "merge" and not configured:
        updates["approved_tree"] = None
    if not passed:
        feedback = list(state.get("feedback") or [])
        feedback.append(
            "Checks failed on the current tree:\n"
            + _format_check_result(checks_result, int(deps.check_timeout_s))
        )
        updates["feedback"] = feedback
        updates["checks_mode"] = "review"
    return updates


def _verifier_task(deps: GraphDeps, state: GraphState, role: str) -> str:
    ws = _ws(state)
    return (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(state.get("plan"))
        + "\n\n"
        + _checks_text(state)
        + "\n\n"
        + _files_text(deps, ws, state)
        + "\n\n"
        + _reports_text(state, PRE_REPORT_ROLES, "Reports from product, architect and design")
        + (_reports_text(state, ("release",), "Release report") if role == "review" else "")
        + _feedback_text(state)
        + _join_notes(state, role, "Notes")
        + f"Judge the current snapshot and return your {role} verdict."
    )


def _invalid_verdict_updates(
    deps: GraphDeps,
    state: GraphState,
    role: str,
    message: str,
    *,
    run: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    invalid = dict(state.get("invalid") or {})
    count = int(invalid.get(role, 0)) + 1
    invalid[role] = count
    attempts = _bumped_attempts(state, role)
    if count <= 1:
        result: dict[str, Any] = {
            "invalid": invalid,
            "attempts": attempts,
            "ask": None,
            "resume_to": None,
            "last": {"role": role, "kind": "invalid", "message": message},
        }
        if runs is not None:
            result["runs"] = runs
        return result
    context: dict[str, Any] = {"role": role, "error": message[:2000]}
    if run is not None:
        context["run"] = run
    payload = _ask_payload(
        "invalid_verdict",
        f"{role} returned an invalid verdict twice ({message[:1000]}). "
        "Suggested answer: retry (new session) or abandon.",
        context,
    )
    extra: dict[str, Any] = {
        "invalid": invalid,
        "attempts": attempts,
        "last": {"role": role, "kind": "invalid", "message": message},
    }
    if runs is not None:
        extra["runs"] = runs
    return _ask_update(role, payload, **extra)


def _verdict_node(deps: GraphDeps, state: GraphState, role: str) -> dict[str, Any]:
    expected_tree = state.get("tree")
    if not isinstance(expected_tree, str) or not expected_tree:
        payload = _ask_payload(
            "invalid_verdict",
            f"{role} cannot judge a ticket without a current snapshot. Suggested answer: retry.",
            {"role": role, "error": "missing tree"},
        )
        return _ask_update(role, payload, last={"role": role, "kind": "invalid"})
    task = _verifier_task(deps, state, role)
    request, result, before, after, session_id = _run_role(
        deps, state, role, expected_tree[:12], task
    )
    run = _run_entry(request, result)
    runs = _append_run(state, run)
    if before != expected_tree or _tree_changed(before, after):
        return _tree_changed_updates(
            state,
            role,
            {"attempts": _bumped_attempts(state, role), "runs": runs},
            before,
            after,
        )
    if result.status is not Status.OK:
        return _role_failed_updates(state, role, result, run=run, runs=runs)
    verdict = _parse_output(result, Output.VERDICT)
    if verdict is None:
        return _invalid_verdict_updates(
            deps, state, role, "missing or invalid verdict output", run=run, runs=runs
        )
    if verdict.get("verdict") == "accept" and not _is_accept(verdict):
        return _invalid_verdict_updates(
            deps,
            state,
            role,
            "accept verdict lists blocker/major findings",
            run=run,
            runs=runs,
        )
    attempts = _bumped_attempts(state, role)
    invalid = dict(state.get("invalid") or {})
    invalid[role] = 0
    follow_ups = _add_followups(deps, state, session_id, verdict)
    verdicts = {k: dict(v) for k, v in (state.get("verdicts") or {}).items()}
    verdicts[role] = {"tree": expected_tree, "verdict": verdict}
    if _is_accept(verdict):
        updates: dict[str, Any] = {
            "verdicts": verdicts,
            "invalid": invalid,
            "attempts": attempts,
            "follow_ups": follow_ups,
            "runs": runs,
            "ask": None,
            "resume_to": None,
            "last": {"role": role, "kind": "accept"},
        }
        if role == "review":
            updates["approved_tree"] = expected_tree
        return updates
    feedback = list(state.get("feedback") or [])
    feedback.append(_format_findings(role, verdict))
    return {
        "verdicts": verdicts,
        "invalid": invalid,
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "feedback": feedback,
        "ask": None,
        "resume_to": None,
        "last": {"role": role, "kind": "reject"},
    }


def _qa_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _verdict_node(deps, state, "qa")


def _security_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _verdict_node(deps, state, "security")


def _review_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    return _verdict_node(deps, state, "review")


def _commit_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    approved = state.get("approved_tree")
    plan = state.get("plan") or {}
    verdicts = state.get("verdicts") or {}
    required = {"review"} | {r for r in ("qa", "security") if r in _plan_roles(state)}
    for role in sorted(required):
        entry = verdicts.get(role)
        if not entry or entry.get("tree") != approved:
            raise RuntimeError(f"commit without {role} accept for approved tree")
        if not _is_accept(entry.get("verdict") or {}):
            raise RuntimeError(f"commit with non-accept {role} verdict")
    if not approved:
        raise RuntimeError("commit without approved tree")
    ws = _ws(state)
    try:
        sha = deps.workspace.commit(ws, str(plan.get("commit_message") or "factory change"), approved)
    except WorktreeRepairable:
        raise
    except WorkspaceError as exc:
        refusals = int(state.get("commit_refusals") or 0) + 1
        error_text = deps.redact(str(exc))
        feedback = list(state.get("feedback") or [])
        feedback.append("Commit refused: " + json.dumps(error_text))
        if refusals >= 2:
            payload = _ask_payload(
                "commit_refused",
                f"Commit refused twice in a row: {json.dumps(error_text)}. "
                "Suggested answer: retry (checks and all verdicts run again) or abandon.",
                {"node": "commit", "error": error_text, "refusals": refusals},
            )
            return _ask_update(
                "checks",
                payload,
                commit_error=error_text,
                commit_refusals=refusals,
                commit_sha=None,
                checks_mode="review",
                verdicts={},
                approved_tree=None,
                feedback=feedback,
                last={"node": "commit", "kind": "refused_limit"},
            )
        return {
            "commit_error": error_text,
            "commit_refusals": refusals,
            "commit_sha": None,
            "checks_mode": "review",
            "verdicts": {},
            "approved_tree": None,
            "feedback": feedback,
            "ask": None,
            "resume_to": None,
            "last": {"node": "commit", "kind": "mismatch"},
        }
    return {
        "commit_error": None,
        "commit_refusals": 0,
        "commit_sha": sha,
        "ask": None,
        "resume_to": None,
        "last": {"node": "commit", "kind": "ok"},
    }


def _merge_detail_updates(
    deps: GraphDeps, state: Mapping[str, Any], detail: str
) -> dict[str, Any]:
    text = deps.redact(str(detail or ""))
    if not text:
        return {}
    notes = [str(n) for n in (state.get("result_notes") or [])]
    notes.append(text)
    base = state.get("result")
    result = dict(base) if isinstance(base, dict) else {}
    result["notes"] = list(notes)
    return {"result_notes": notes, "result": result}


def _sync_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    ws = _ws(state)
    merge = deps.workspace.merge_integration(ws)
    note_updates = _merge_detail_updates(deps, state, merge.detail)
    if merge.status == "conflict":
        conflict_round = int(state.get("conflict_round") or 0) + 1
        conflict_limit = int(state.get("conflict_limit") or deps.limits.conflict_rounds)
        files = list(merge.files)
        quoted = _quoted_names(files) or "unknown"
        if conflict_round > conflict_limit:
            last = _last_feedback(state)
            last_line = f" Last feedback: {last}" if last else ""
            payload = _ask_payload(
                "conflict_limit",
                f"Merge conflict limit reached ({conflict_limit}); files: {quoted}.{last_line} "
                "Suggested answer: retry to resolve with another set of conflict rounds, or abandon.",
                {
                    "files": files,
                    "conflict_round": conflict_round,
                    "limit": conflict_limit,
                    "last_feedback": last,
                },
            )
            updates = _ask_update(
                "build",
                payload,
                conflict_round=conflict_round,
                sync_route="build",
                last={"node": "sync", "kind": "conflict_limit"},
            )
            updates.update(note_updates)
            return updates
        feedback = list(state.get("feedback") or [])
        feedback.append(
            "Merge conflict in: " + (_quoted_names(files) or "(unknown files)")
            + ". Resolve the conflict in the worktree; do not commit; "
            "checks and all verdicts will run again."
        )
        updates = {
            "conflict_round": conflict_round,
            "feedback": feedback,
            "checks_mode": "review",
            "sync_route": "build",
            "ask": None,
            "resume_to": None,
            "last": {"node": "sync", "kind": "conflict"},
        }
        updates.update(note_updates)
        return updates
    snapshot = deps.workspace.snapshot(ws)
    if snapshot != state.get("checked_tree"):
        updates = {
            "checks_mode": "merge",
            "sync_route": "checks",
            "ask": None,
            "resume_to": None,
            "last": {"node": "sync", "kind": "merged"},
        }
        updates.update(note_updates)
        return updates
    updates = {
        "sync_route": "integrate",
        "ask": None,
        "resume_to": None,
        "last": {"node": "sync", "kind": "up_to_date"},
    }
    updates.update(note_updates)
    return updates


def _integrate_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    ws = _ws(state)
    result = deps.workspace.integrate(ws)
    if result.status == "integrated":
        if not result.sha:
            payload = _ask_payload(
                "integrate_error",
                "Integration reported success without a commit sha. Suggested answer: retry.",
                {"detail": result.detail},
            )
            return _ask_update(
                "sync", payload, integrate_route="ask", last={"node": "integrate", "kind": "error"}
            )
        return {
            "integrated_sha": result.sha,
            "integrate_route": "finish",
            "ask": None,
            "resume_to": None,
            "last": {"node": "integrate", "kind": "integrated", "sha": result.sha},
        }
    if result.status == "moved":
        moved = int(state.get("moved_rounds") or 0) + 1
        if moved > SYNC_MOVED_MAX:
            payload = _ask_payload(
                "moved_limit",
                f"Integration branch moved {moved} times; giving up. Suggested answer: retry or abandon.",
                {"count": moved},
            )
            return _ask_update(
                "sync",
                payload,
                moved_rounds=moved,
                integrate_route="ask",
                last={"node": "integrate", "kind": "moved_limit"},
            )
        return {
            "moved_rounds": moved,
            "integrate_route": "sync",
            "ask": None,
            "resume_to": None,
            "last": {"node": "integrate", "kind": "moved"},
        }
    payload = _ask_payload(
        "blocked",
        f"Integration blocked: {result.detail[:1000]}. "
        "Resolve and answer to retry, or 'abandon'.",
        {"detail": result.detail},
    )
    return _ask_update(
        "integrate", payload, integrate_route="ask", last={"node": "integrate", "kind": "blocked"}
    )


def _ask_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    request = state.get("ask") or {}
    payload = {
        "kind": request.get("kind", ""),
        "question": request.get("question", ""),
        "context": request.get("context") if isinstance(request.get("context"), dict) else {},
    }
    answer = interrupt(payload)
    text = answer if isinstance(answer, str) else str(answer)
    if text.strip().lower() == "abandon":
        return {
            "ask": None,
            "resume_to": None,
            "failed_reason": "abandoned by user",
            "last": {"node": "ask", "kind": "abandoned"},
        }
    kind = str(payload.get("kind") or "")
    resume_to = str(state.get("resume_to") or "plan")
    updates: dict[str, Any] = {
        "ask": None,
        "resume_to": resume_to,
        "worktree_repair": False,
        "last": {"node": "ask", "kind": "answered"},
    }
    if kind == "round_limit":
        updates["round_limit"] = int(state.get("round") or 0) + int(deps.limits.build_rounds)
    elif kind == "conflict_limit":
        updates["conflict_limit"] = int(state.get("conflict_round") or 0) + int(deps.limits.conflict_rounds)
    elif kind == "moved_limit":
        updates["moved_rounds"] = 0
    elif kind == "diff_too_large":
        context = payload.get("context") or {}
        consent_tree = context.get("tree") if isinstance(context, dict) else None
        updates["large_diff_consent_tree"] = str(consent_tree or state.get("tree") or "")
        updates["resume_to"] = "checks"
        resume_to = "checks"
    elif kind == "tree_changed":
        if resume_to == "checks":
            updates["checks_mode"] = "review"
            updates["verdicts"] = {}
            updates["approved_tree"] = None
            updates["resume_to"] = "checks"
    elif kind == "commit_refused":
        updates["commit_refusals"] = 0
    if resume_to == "plan":
        guidance = list(state.get("plan_guidance") or [])
        guidance.append(text)
        updates["plan_guidance"] = guidance
    elif resume_to == "build":
        feedback = list(state.get("feedback") or [])
        feedback.append(f"User guidance: {text}")
        updates["feedback"] = feedback
    else:
        notes = {k: list(v) for k, v in (state.get("notes") or {}).items()}
        notes.setdefault(resume_to, []).append(text)
        updates["notes"] = notes
        invalid = dict(state.get("invalid") or {})
        if resume_to in invalid:
            invalid[resume_to] = 0
            updates["invalid"] = invalid
    return updates


def _finish_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    sha = state.get("integrated_sha")
    reason = state.get("failed_reason")
    follow_ups = [dict(r) for r in (state.get("follow_ups") or [])]
    unqueued = [f"{r.get('title', '')}: {r.get('details', '')}" for r in follow_ups if not r.get("queued")]
    checks_result = state.get("checks_result") or {}
    no_checks = not list(state.get("checks") or [])
    result = {
        "status": "integrated" if sha else "failed",
        "sha": sha if sha else None,
        "reason": reason if reason else None,
        "no_checks": bool(no_checks),
        "checks_note": "no checks configured" if no_checks else "",
        "checks": checks_result,
        "follow_ups": follow_ups,
        "follow_ups_text": "\n".join(unqueued),
        "notes": [str(n) for n in (state.get("result_notes") or [])],
        "runs": [dict(r) for r in (state.get("runs") or [])],
    }
    return {"finished": True, "result": result, "last": {"node": "finish", "kind": "done"}}


# --- graph ------------------------------------------------------------------

def build_graph(deps: GraphDeps, checkpointer: Any):
    _disable_tracing()

    def node(name: str, fn: Callable[[GraphState], dict[str, Any]]):
        def wrapped(state: GraphState) -> dict[str, Any]:
            try:
                updates = fn(state)
            except WorktreeRepairable as exc:
                updates = _worktree_repair_updates(state, exc, deps.redact)
            except WorkspaceError as exc:
                updates = _workspace_error_updates(name, state, exc, deps.redact)
            _after_side_effects(name)
            return updates
        wrapped.__name__ = f"node_{name}"
        return wrapped

    builder = StateGraph(GraphState)
    builder.add_node("prepare", node("prepare", lambda s: _prepare(deps, s)))
    builder.add_node("plan", node("plan", lambda s: _plan_node(deps, s)))
    builder.add_node("product", node("product", lambda s: _product_node(deps, s)))
    builder.add_node("architect", node("architect", lambda s: _architect_node(deps, s)))
    builder.add_node("design", node("design", lambda s: _design_node(deps, s)))
    builder.add_node("build", node("build", lambda s: _build_node(deps, s)))
    builder.add_node("checks", node("checks", lambda s: _checks_node(deps, s)))
    builder.add_node("qa", node("qa", lambda s: _qa_node(deps, s)))
    builder.add_node("security", node("security", lambda s: _security_node(deps, s)))
    builder.add_node("release", node("release", lambda s: _release_node(deps, s)))
    builder.add_node("review", node("review", lambda s: _review_node(deps, s)))
    builder.add_node("commit", node("commit", lambda s: _commit_node(deps, s)))
    builder.add_node("sync", node("sync", lambda s: _sync_node(deps, s)))
    builder.add_node("integrate", node("integrate", lambda s: _integrate_node(deps, s)))
    builder.add_node("ask", node("ask", lambda s: _ask_node(deps, s)))
    builder.add_node("finish", node("finish", lambda s: _finish_node(deps, s)))

    def conditional(
        source: str, path: Callable[[GraphState], str], targets: tuple[str, ...]
    ) -> None:
        builder.add_conditional_edges(source, path, {target: target for target in targets})

    builder.add_edge(START, "prepare")
    conditional("prepare", _route_after_prepare, ("ask", "plan", "build"))
    conditional("plan", _route_after_plan, ("ask", "product", "architect", "design", "build"))
    conditional("product", lambda s: _route_after_pre(s, "product"), ("ask", "architect", "design", "build"))
    conditional("architect", lambda s: _route_after_pre(s, "architect"), ("ask", "design", "build"))
    conditional("design", lambda s: _route_after_pre(s, "design"), ("ask", "build"))
    conditional("build", _route_after_build, ("ask", "build", "checks"))
    conditional(
        "checks",
        _route_after_checks,
        ("ask", "build", "integrate", "qa", "security", "release", "review", "commit"),
    )
    conditional(
        "qa",
        lambda s: _route_after_verifier(s, "qa"),
        ("ask", "qa", "build", "security", "release", "review", "commit"),
    )
    conditional(
        "security",
        lambda s: _route_after_verifier(s, "security"),
        ("ask", "security", "build", "release", "review", "commit"),
    )
    conditional(
        "release",
        lambda s: _route_after_verifier(s, "release"),
        ("ask", "build", "review", "commit"),
    )
    conditional(
        "review",
        lambda s: _route_after_verifier(s, "review"),
        ("ask", "review", "build", "commit"),
    )
    conditional("commit", _route_after_commit, ("ask", "build", "checks", "sync"))
    conditional("sync", _route_after_sync, ("ask", "build", "checks", "integrate"))
    conditional("integrate", _route_after_integrate, ("ask", "build", "finish", "sync"))
    conditional(
        "ask",
        _route_after_ask,
        (
            "finish", "prepare", "plan", "product", "architect", "design", "build",
            "checks", "qa", "security", "release", "review", "commit", "sync", "integrate",
        ),
    )
    builder.add_edge("finish", END)
    return builder.compile(checkpointer=checkpointer)
