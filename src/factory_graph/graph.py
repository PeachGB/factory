"""LangGraph workflow for one ticket: plan, build, check, verify, integrate."""
from __future__ import annotations

import json
import os
import queue
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import rescue
from .config import ROLE_OUTPUT
from .contracts import (
    MERGE_FILES_MAX,
    OUTPUT_MODELS,
    Access,
    ChangesPort,
    Checks,
    CommandResult,
    Diagnosis,
    FollowUps,
    Harness,
    MergeResult,
    MergeStep,
    MergeStepError,
    ModelRef,
    NullChanges,
    NullRecorder,
    NullSubtickets,
    Output,
    RecorderPort,
    RoleRequest,
    RoleResult,
    Status,
    Subtickets,
    Verdict,
    Workspace,
    WorkspaceError,
    WorkspaceInfo,
    WorktreeRepairable,
    shown,
)
from .pipeline import Compiled, reachable
from .pipeline import compile as compile_pipeline
from .rescue import Rescue

def _disable_tracing() -> None:
    # Tracing would upload prompts, diffs and state. Always off inside the worker process.
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING"] = "false"


_disable_tracing()

RECURSION_LIMIT = 2000     # a safety net, not the bound: rounds are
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
    split_depth: int
    subtickets_per_split: int


def _identity_redact(text: str) -> str:
    return text


@dataclass(frozen=True)
class GraphDeps:
    """Harness, model, prompt and settings are looked up by node key: the node's id, or "lead" for the lead."""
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
    recorder: RecorderPort = NullRecorder()
    changes: ChangesPort = NullChanges()
    # Asked each time the gate is reached, so switching the project to manual also holds a running ticket.
    approval_required: Callable[[], bool] = lambda: False
    escalated_harness_for: Callable[[str], Harness | None] = lambda key: None
    # Tells why the checks cannot run and what would fix it (rescue.py). None: every stop is a plain question.
    rescue: Rescue | None = None
    max_turn_continuations: int = 2
    subtickets: Subtickets = NullSubtickets()


class Flow:
    """A compiled pipeline, plus what the engine asks about its nodes."""

    def __init__(self, compiled: Compiled) -> None:
        self.nodes = compiled.nodes
        self.edges = compiled.edges
        self.entry = compiled.entry
        self.terminal = compiled.terminal
        self.fixer = compiled.fixer
        self.writers = compiled.writers
        self.groups = compiled.groups
        self.must_accept = compiled.must_accept
        self.must_approve = compiled.must_approve
        self.roles = compiled.roles
        self.kind = compiled.doc.kind
        self.checks = next((n.id for n in compiled.doc.nodes if n.type == "checks"), None)
        before: set[str] = set(self.nodes)
        if self.checks is not None:
            links: dict[str, list[str]] = {}
            for (source, _on), target in self.edges.items():
                links.setdefault(source, []).append(target)
            before = reachable({n: links.get(n, []) for n in self.nodes}, self.entry, {self.checks})
            for writer in self.writers:
                before |= reachable({n: links.get(n, []) for n in self.nodes}, writer, {self.checks})
        reports = [
            n.id for n in compiled.doc.nodes
            if n.type == "agent" and n.id not in self.writers and self.roles[n.id] != "lead"
            and self.output(n.id) is Output.REPORT
        ]
        self.pre_reports = tuple(r for r in reports if (self.nodes[r].group or r) in before)
        self.post_reports = tuple(r for r in reports if r not in self.pre_reports)
        self.agent_keys = tuple(self.key(n.id) for n in compiled.doc.nodes if n.type == "agent")

    def output(self, node: str) -> Output:
        return ROLE_OUTPUT[self.roles[node]]

    def key(self, node: str) -> str:
        """What the state, the settings and the sessions of an agent node are filed under."""
        return "lead" if self.roles.get(node) == "lead" else node

    def node(self, key: str) -> str:
        return self.entry if key == "lead" else key

    def role(self, key: str) -> str:
        return self.roles[self.node(key)]

    def agent(self, key: str) -> str:
        return self.nodes[self.node(key)].agent

    def is_agent(self, name: str) -> bool:
        node = self.nodes.get(name)
        return node is not None and node.type == "agent"


@lru_cache(maxsize=1)
def classic() -> Flow:
    """The pipeline of tickets that carry none: the fixed graph of the first version."""
    from . import config
    from .agents import builtin_agents

    text = resources.files("factory_graph").joinpath("builtin", "pipelines", "classic.json").read_text("utf-8")
    return Flow(compile_pipeline(json.loads(text), builtin_agents(config.defaults())))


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
    builder_report: dict[str, Any] | None   # the report of the last finished build round
    verdicts: dict[str, dict[str, Any]]
    attempts: dict[str, int]
    continuations: dict[str, int]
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
    last: dict[str, Any] | None
    finished: bool
    result: dict[str, Any] | None
    # Since pipelines are documents. Read with .get: older checkpoints do not have them.
    kind: str
    template: str
    priority: str
    assumptions: list[str]
    steps: int
    outcome: str | None
    redirect: str | None
    changes: list[dict[str, Any]]
    answers: dict[str, dict[str, str]]
    builders: list[str]
    rejections: int
    approval: dict[str, Any] | None
    reported_tree: str | None
    integrated_base: str | None
    merge_step: dict[str, Any] | None
    checks_proposed: bool               # an agent proposed the checks: they have to pass on the untouched code
    depth: int
    phase: str
    split_reason: str | None
    split_requested: dict[str, Any] | None
    split_output: dict[str, Any] | None
    split_children: list[dict[str, Any]] | None
    too_big: dict[str, Any] | None      # why an agent that writes code sent the ticket back to the lead; once
    stronger: bool                      # autofix.py: the writers go on with their stronger model


def initial_state(
    ticket_id: str,
    generation: int,
    title: str,
    details: str,
    repo: str | Path,
    checks: list[str] | tuple[str, ...],
    *,
    kind: str = "work",
    template: str = "free",
    priority: str = "normal",
    assumptions: Sequence[str] = (),
    plan: Mapping[str, Any] | None = None,
    depth: int = 0,
    phase: str = "work",
    split_reason: str | None = None,
) -> dict[str, Any]:
    """`plan` is for kinds without a lead: a merge ticket knows its task from the start."""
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
        "plan": None if plan is None else dict(plan),
        "plan_guidance": [],
        "feedback": [],
        "notes": {},
        "reports": {},
        "builder_report": None,
        "verdicts": {},
        "attempts": {},
        "continuations": {},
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
        "last": None,
        "finished": False,
        "result": None,
        "kind": str(kind),
        "template": str(template),
        "priority": str(priority),
        "assumptions": [str(a) for a in assumptions],
        "steps": 0,
        "outcome": None,
        "redirect": None,
        "changes": [],
        "answers": {},
        "builders": [],
        "rejections": 0,
        "approval": None,
        "reported_tree": None,
        "integrated_base": None,
        "depth": int(depth),
        "phase": str(phase),
        "split_reason": None if split_reason is None else str(split_reason),
        "split_requested": None,
        "split_output": None,
        "split_children": None,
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
    if state.get("reported_tree"):
        return ("reported", str(state["reported_tree"]))
    if state.get("split_children"):
        return ("split", None)
    if state.get("split_requested"):
        requested = state["split_requested"]
        reason = requested.get("reason") if isinstance(requested, Mapping) else requested
        return ("split_requested", str(reason or ""))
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


def _bumped_attempts(state: Mapping[str, Any], *keys: str) -> dict[str, int]:
    attempts = dict(state.get("attempts") or {})
    for key in keys:
        attempts[key] = int(attempts.get(key, 0)) + 1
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
    if output is Output.PLAN and parsed.get("split") is None:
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
    parts = [f"Ticket {state['ticket_id']}: {state['title']}"]
    if details:
        parts.append(details)
    for heading, items in (
        ("Assumptions agreed with the user", state.get("assumptions") or []),
        ("Answers from the user", [
            f"{a['question']}\nAnswer: {a['text']}" for a in (state.get("answers") or {}).values()
        ]),
        ("Changes requested by the user", [c["text"] for c in state.get("changes") or []]),
    ):
        if items:
            parts.append(f"{heading}:\n" + "\n".join("- " + _indent_continuations(i, "  ") for i in items))
    return "\n\n".join(parts)


def _plan_text(plan: Mapping[str, Any] | None) -> str:
    if not plan:
        return "No plan."
    criteria = "\n".join(f"- {c}" for c in (plan.get("acceptance_criteria") or []))
    assumptions = "".join(f"- {a}\n" for a in (plan.get("assumptions") or []))
    return (
        f"Summary: {plan.get('summary', '')}\n"
        f"Acceptance criteria:\n{criteria}\n"
        + (f"Assumptions of the lead:\n{assumptions}" if assumptions else "")
        + f"Build task: {plan.get('build_task', '')}\n"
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


BUILDER_SUMMARY_MAX = 800
BUILDER_RISK_MAX = 300
BUILDER_RISKS_MAX = 3


def _capped(text: Any, limit: int) -> str:
    """One line of text, cut to `limit` characters with a mark that it was cut."""
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 3].rstrip() + "..."


def _builder_explanation(report: Any) -> tuple[str, dict[str, Any] | None]:
    """Why the last build round left no file, in the builder's own words and short enough for a question, plus
    the same report shortened for the question's context (None when there is no report)."""
    if not isinstance(report, Mapping):
        return "No builder report is available to say why.", None
    summary = _capped(report.get("summary"), BUILDER_SUMMARY_MAX)
    risks = [_capped(risk, BUILDER_RISK_MAX) for risk in (report.get("risks") or []) if str(risk).strip()]
    risks = risks[:BUILDER_RISKS_MAX]
    said = f"It reported: {summary}" if summary else "It reported no summary."
    if summary and summary[-1] not in ".!?":
        said += "."
    if risks:
        said += " Risks: " + "; ".join(risks) + "."
    return said, {"summary": summary, "risks": risks}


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


def _first_names(names: Sequence[str], unmarked: int = 0) -> str:
    """`unmarked`: the first ones are never cut, because nothing else would tell of them."""
    shown_max = max(MERGE_FILES_MAX, unmarked)
    more = len(names) - shown_max
    return _quoted_names(names[:shown_max]) + (f" and {more} more ({len(names)} in total)" if more > 0 else "")


_ATTRIBUTES_CONFLICT = (
    " A .gitattributes is in conflict: every file it names, also one that is not in conflict, is now on disk in the "
    "encoding and with the line endings of the last line that matches it. If you keep another line, write those "
    "files again in the encoding of the line you keep; otherwise git would store wrong text, and the merge is sent "
    "back to you."
)


def _conflicts_text(merge: MergeResult) -> str:
    if not merge.kinds:
        return _first_names(merge.files, merge.unmarked)
    listed = zip(merge.files[:MERGE_FILES_MAX], merge.kinds, strict=False)
    rows = [f"- {json.dumps(name)}: {kind}" for name, kind in listed]
    if len(merge.files) > MERGE_FILES_MAX:
        rows.append(
            f"- and {len(merge.files) - MERGE_FILES_MAX} more, all with conflict markers; {len(merge.files)} files "
            "in total"
        )
    return "\n" + "\n".join(rows) + "\n"


def _with_unmarked(plan: Mapping[str, Any], merge: MergeResult) -> dict[str, Any]:
    """The reviewer's plan with the conflicts that the diff may not show: a file that stays as the destination has it
    is not in it."""
    rows = "; ".join(
        f"{json.dumps(shown(name))} ({kind})"
        for name, kind in zip(merge.files[:merge.unmarked], merge.kinds, strict=False)
    )
    return {**plan, "acceptance_criteria": [
        *(plan.get("acceptance_criteria") or []),
        "These conflicts left no markers, and the diff does not show a file that stayed as the destination has it. "
        f"The resolver's report says what was decided for each one, and why: {rows}.",
    ]}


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


def _merge_stuck_updates(
    node: str, exc: MergeStepError, redact: Callable[[str], str],
) -> dict[str, Any]:
    text = redact(str(exc))
    payload = _ask_payload(
        "merge_stuck", f"{text} Suggested answer: retry or abandon.",
        {"node": node, "error": text, "files": list(exc.step["files"])},
    )
    return _ask_update(node, payload, merge_step=exc.step, last={"node": node, "kind": "merge_stuck"})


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


# --- routing ----------------------------------------------------------------
#
# Every node leaves an `outcome`; the document says where that leads. `ask`, `redirect` and `worktree_repair`
# come first: they are the engine's and no drawing shows them.

GATE = "approval"          # the approval that manual mode puts in front of the commit


def _unplanned(flow: Flow, node: str, state: Mapping[str, Any]) -> bool:
    return bool(flow.nodes[node].optional) and flow.roles[node] not in _plan_roles(state)


def _accepted(state: Mapping[str, Any], key: str, tree: Any) -> bool:
    entry = (state.get("verdicts") or {}).get(key)
    return bool(tree and entry and entry.get("tree") == tree and _is_accept(entry.get("verdict") or {}))


def _agent_done(flow: Flow, node: str, state: Mapping[str, Any]) -> bool:
    """Has this node nothing to do for the current tree?"""
    if node in flow.writers or flow.roles[node] == "lead":
        return False
    if _unplanned(flow, node, state):
        return True
    tree = state.get("tree")
    if flow.output(node) is Output.VERDICT:
        return _accepted(state, node, tree)
    entry = (state.get("reports") or {}).get(node)
    return bool(node in flow.post_reports and tree and entry and entry.get("tree") == tree)


def _skipped_outcome(flow: Flow, name: str, state: Mapping[str, Any]) -> str | None:
    node = flow.nodes[name]
    if node.type == "agent" and _agent_done(flow, name, state):
        return "accept" if flow.output(name) is Output.VERDICT else "ok"
    if node.type == "group" and all(_agent_done(flow, m, state) for m in flow.groups[name]):
        return "accept"
    if node.type == "question" and name in (state.get("answers") or {}):
        return "answered"
    if node.type == "approval" and _approved(state, state.get("tree")):
        return "approved"
    return None


def _approved(state: Mapping[str, Any], tree: Any) -> bool:
    return bool(tree) and (state.get("approval") or {}).get("tree") == tree


def _resolve(deps: GraphDeps, flow: Flow, target: str, state: Mapping[str, Any]) -> str:
    """The next node that has work to do. Ends: a node with write access is never skipped, and without
    those the document has no cycle (V5)."""
    while (outcome_ := _skipped_outcome(flow, target, state)) is not None:
        target = flow.edges[target, outcome_]
    if flow.nodes[target].type == "integrate":
        return GATE if deps.approval_required() else "commit"
    return target


def _route(deps: GraphDeps, flow: Flow, name: str, state: Mapping[str, Any]) -> str:
    if state.get("ask"):
        automatic = deps.rescue is not None and state["ask"].get("kind") in rescue.AUTOMATIC
        return "diagnose" if automatic and name != "diagnose" else "ask"
    if state.get("redirect"):
        return str(state["redirect"])
    if state.get("split_requested"):
        return "finish"
    if state.get("worktree_repair") and flow.fixer:
        return flow.fixer
    result = str(state.get("outcome") or "")
    if result == "again":
        return name
    engine = {
        ("prepare", "ok"): flow.entry if flow.kind in ("subdivide", "plan") else "precheck",
        ("precheck", "ok"): flow.entry,
        (GATE, "approved"): "commit",
        ("commit", "ok"): "sync",
        ("sync", "ok"): "integrate",
        ("sync", "changed"): flow.checks,
        ("sync", "next"): flow.entry,
        ("integrate", "moved"): "sync",
        ("integrate", "integrated"): "finish",
        (flow.terminal, "reported"): "finish",
        (flow.terminal, "split"): "finish",
    }.get((name, result))
    if engine is not None:
        return engine
    if name == flow.checks and result == "pass" and state.get("checks_mode") == "merge" and state.get("checks"):
        # Reviewed work merged cleanly with reviewed work, and the checks pass on the result.
        return "integrate"
    return _resolve(deps, flow, flow.edges[flow.terminal if name == "sync" else name, result], state)


def _route_after_ask(state: GraphState) -> str:
    if state.get("failed_reason"):
        return "finish"
    if state.get("ask"):
        return "diagnose"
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


def _limit_reason(deps: GraphDeps, key: str, result: RoleResult) -> str:
    parts = [str(h) for h in (result.handovers or ()) if str(h)]
    if result.error:
        error_text = str(result.error)
        parts.append(f"{result.model}: {error_text}" if result.model else error_text)
    elif result.text:
        parts.append(str(result.text))
    return deps.redact("; ".join(parts or [f"{key} unavailable"]))


def _request(
    deps: GraphDeps, state: Mapping[str, Any], key: str, session_key: str, task: str,
) -> RoleRequest:
    settings = deps.roles[key]
    return RoleRequest(
        ticket_id=str(state["ticket_id"]),
        role=key,
        instructions=deps.prompt_for(key),
        task=task,
        cwd=Path(str(state["ws_path"])),
        access=settings.access,
        output=settings.output,
        session_id=_session_id(state, key, session_key),
        model=deps.model_for(key),
        timeout_s=int(settings.timeout_s),
        max_turns=int(settings.max_turns),
    )


def _harness(deps: GraphDeps, state: Mapping[str, Any], key: str) -> Harness:
    settings = deps.roles[key]
    if settings.access is Access.WRITE:
        after = int(getattr(settings, "escalate_after", 2))
        if int(state.get("rejections") or 0) >= after or state.get("stronger"):
            stronger = deps.escalated_harness_for(key)
            if stronger is not None:
                return stronger
    return deps.harness_for(key)


_RUN_STATE = {
    Status.OK: "ok",
    Status.LIMIT: "limit",
    Status.TIMEOUT: "timeout",
    Status.TURNS: "failed",
}


def _continuations_update(
    state: Mapping[str, Any], session_id: str, count: int,
) -> dict[str, Any]:
    continuations = {
        str(key): int(value)
        for key, value in (state.get("continuations") or {}).items()
    }
    continuations[str(session_id)] = int(count)
    return {"continuations": continuations}


def _turn_limit_text(role: str, turns: int, continuations: int) -> str:
    return (
        f"{role} hit the turn limit: max turns exceeded "
        f"({int(turns)} turns, {int(continuations)} continuations)."
    )


def _execute(
    deps: GraphDeps, flow: Flow, state: Mapping[str, Any], request: RoleRequest,
) -> tuple[RoleResult, int]:
    """One role run with its record and turn-limit continuations. Safe in a thread of a group."""
    def start() -> None:
        deps.recorder.run_started(
            key=request.session_id, ticket_id=request.ticket_id, generation=int(state["generation"]),
            node=flow.node(request.role), agent=flow.agent(request.role), role=flow.role(request.role),
            round=int(state.get("round") or 0), tree=state.get("tree"),
        )

    start()
    result = _redact_result(deps, _harness(deps, state, request.role).run(request))
    output = _parse_output(result, request.output)
    count = int((state.get("continuations") or {}).get(request.session_id, 0))
    while (
        result.status is Status.TURNS
        and output is None
        and count < int(deps.max_turn_continuations)
    ):
        count += 1
        deps.recorder.event(
            "turn_continued",
            {"role": request.role, "session_id": request.session_id, "continuation": count},
            ticket_id=request.ticket_id,
        )
        start()
        result = _redact_result(deps, _harness(deps, state, request.role).run(request))
        output = _parse_output(result, request.output)
    run_state = _RUN_STATE.get(result.status, "failed")
    error = result.error
    if run_state == "ok" and output is None:
        run_state, error = "failed", f"invalid or missing {request.output.value}"
    deps.recorder.run_finished(
        request.session_id, state=run_state, model=result.model, handovers=result.handovers,
        output=output, error=error, usage=result.usage,
    )
    return result, count


def _run_role(
    deps: GraphDeps,
    flow: Flow,
    state: Mapping[str, Any],
    role: str,
    key: str,
    task: str,
) -> tuple[RoleRequest, RoleResult, str | None, str | None, str, int]:
    request = _request(deps, state, role, key, task)
    ws = _ws(state)
    before: str | None = None
    if request.access is not Access.WRITE:
        before = deps.workspace.snapshot(ws)
    result, count = _execute(deps, flow, state, request)
    after: str | None = None
    if before is not None:
        after = deps.workspace.snapshot(ws)
    if result.status is Status.LIMIT and (before is None or after == before):
        raise ProvidersUnavailable(
            _limit_reason(deps, role, result), permanent=bool(getattr(result, "permanent", False)),
        )
    return request, result, before, after, request.session_id, count


def _run_entry(
    request: RoleRequest, result: RoleResult, continuations: int = 0,
) -> dict[str, Any]:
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
        "continuations": int(continuations),
    }


def _append_run(state: Mapping[str, Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    runs = [dict(r) for r in (state.get("runs") or [])]
    session_id = run.get("session_id")
    for index, existing in enumerate(runs):
        if existing.get("session_id") == session_id:
            runs[index] = dict(run)
            return runs
    runs.append(dict(run))
    return runs


def _failure_status(result: RoleResult) -> str:
    if result.status is Status.TURNS:
        return "TURNS"
    if result.status is Status.TIMEOUT:
        return "TIMEOUT"
    return "FAILED"


def _role_failed_updates(
    flow: Flow,
    state: Mapping[str, Any],
    role: str,
    result: RoleResult,
    message: str | None = None,
    *,
    run: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
    continuations: int = 0,
    turns: int | None = None,
) -> dict[str, Any]:
    attempts = _bumped_attempts(state, role)
    status = _failure_status(result)
    if result.status is Status.TURNS:
        error = message or result.error or result.text or "max turns exceeded"
        question = (
            f"{_turn_limit_text(role, int(turns or 0), continuations)} "
            "Suggested answer: retry or abandon."
        )
    else:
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
    return _ask_update(flow.node(role), payload, **extra)


def _back_to_checks() -> dict[str, Any]:
    """Nothing said about the old tree counts any more."""
    return {"checks_mode": "review", "verdicts": {}, "approved_tree": None}


def _tree_changed_updates(
    flow: Flow,
    role: str,
    updates: dict[str, Any],
    before: str | None,
    after: str | None,
    *,
    roles: Sequence[str] = (),
) -> dict[str, Any]:
    context: dict[str, Any] = {"role": role, "tree_before": before, "tree_after": after}
    if roles:
        context["roles"] = list(roles)
    payload = _ask_payload("tree_changed", TREE_CHANGED_QUESTION, context)
    own = role == "lead" or role in flow.pre_reports or flow.checks is None
    result = dict(updates)
    result.update({
        "ask": payload,
        "resume_to": flow.node(role) if own else flow.checks,
        "last": {"role": role, "kind": "tree_changed"},
    })
    if not own:
        result.update(_back_to_checks())
    return result


def _tree_changed(before: str | None, after: str | None) -> bool:
    return before is not None and after is not None and before != after


# --- nodes ------------------------------------------------------------------

def _prepare(deps: GraphDeps, state: GraphState, flow: Flow | None = None) -> dict[str, Any]:
    flow = flow or classic()
    info = deps.workspace.prepare(str(state["ticket_id"]), str(state["title"]), Path(str(state["repo"])))
    round_limit = state.get("round_limit")
    conflict_limit = state.get("conflict_limit")
    return {
        "ws_path": str(info.path),
        "ws_branch": str(info.branch),
        "ws_base": str(info.base_sha),
        "round_limit": _rounds(deps, flow) if round_limit is None else int(round_limit),
        "conflict_limit": (
            int(deps.limits.conflict_rounds) if conflict_limit is None else int(conflict_limit)
        ),
        "outcome": "ok",
        "last": {"node": "prepare", "kind": "ok"},
    }


def _rounds(deps: GraphDeps, flow: Flow) -> int:
    """Rounds the user grants at a time. Each node with write access spends one when it runs."""
    return int(deps.limits.build_rounds) * max(1, len(flow.writers))


def _plan_node(deps: GraphDeps, flow: Flow, state: GraphState) -> dict[str, Any]:
    guidance = list(state.get("plan_guidance") or [])
    guidance_block = ""
    if guidance:
        guidance_block = "User guidance:\n" + "\n".join(f"- {g}" for g in guidance) + "\n\n"
    task = (
        _ticket_text(state)
        + "\n\n"
        + guidance_block
        + _too_big_text(deps, state)
        + _join_notes(state, "lead", "Notes")
        + "Produce a plan. Ask a question only when a human decision is required first."
    )
    request, result, before, after, session_id, continuations = _run_role(
        deps, flow, state, "lead", str(state.get("round") or 0), task
    )
    run = _run_entry(request, result, continuations)
    runs = _append_run(state, run)
    counter = _continuations_update(state, session_id, continuations)
    if _tree_changed(before, after):
        return _tree_changed_updates(
            flow,
            "lead",
            {"attempts": _bumped_attempts(state, "lead"), "runs": runs, **counter},
            before,
            after,
        )
    if result.status is not Status.OK:
        return {
            **_role_failed_updates(
                flow, state, "lead", result, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    plan = _parse_output(result, Output.PLAN)
    if plan is None:
        return {
            **_role_failed_updates(
                flow, state, "lead", result, "lead returned an invalid or missing plan",
                run=run, runs=runs, continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    follow_ups = _add_followups(deps, state, session_id, plan)
    attempts = _bumped_attempts(state, "lead")
    split = plan.get("split")
    if isinstance(split, Mapping):
        reason = str(split.get("reason") or "")
        depth = int(state.get("depth") or 0)
        limit = int(deps.limits.split_depth)
        if depth + 1 > limit:
            payload = _ask_payload(
                "split_depth",
                "The lead wants to split this ticket again, but the split depth "
                f"limit ({limit}) is reached. Answer with guidance for the lead to "
                "plan it as one ticket, or 'abandon'.",
                {"depth": depth, "limit": limit},
            )
            return _ask_update(
                flow.entry,
                payload,
                plan=plan,
                attempts=attempts,
                follow_ups=follow_ups,
                runs=runs,
                last={"role": "lead", "kind": "split_depth"},
                **counter,
            )
        return {
            "plan": plan,
            "split_requested": {"reason": reason},
            "attempts": attempts,
            "follow_ups": follow_ups,
            "runs": runs,
            "ask": None,
            "resume_to": None,
            "outcome": "ok",
            "last": {"role": "lead", "kind": "split"},
            **counter,
        }
    question = plan.get("question")
    if question:
        payload = _ask_payload(
            "question",
            str(question),
            {"ticket_id": state["ticket_id"], "plan_summary": plan.get("summary", "")},
        )
        return _ask_update(
            flow.entry,
            payload,
            plan=plan,
            attempts=attempts,
            follow_ups=follow_ups,
            runs=runs,
            last={"role": "lead", "kind": "question"},
            **counter,
        )
    return {
        "plan": plan,
        "attempts": attempts,
        "follow_ups": follow_ups,
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "outcome": "ok",
        "last": {"role": "lead", "kind": "ok"},
        **counter,
    }


def _report_node(deps: GraphDeps, flow: Flow, state: GraphState, role: str) -> dict[str, Any]:
    """A report about the task, before anything is checked."""
    task = (
        _ticket_text(state)
        + "\n\n"
        + (f"Plan:\n{_plan_text(state.get('plan'))}\n\n" if flow.kind not in ("research", "plan") else "")
        + (_reports_text(state, flow.pre_reports) if flow.kind in ("research", "plan") else "")
        + _feedback_text(state)
        + _join_notes(state, role, "Notes")
        + (_PLAN_REPORTS.get(flow.role(role), "") if flow.kind == "plan" else "")
        + "Produce your report."
    )
    return _run_report(deps, flow, state, role, str(state.get("round") or 0), task)


# What product and architect do for a whole app, on top of their usual instructions.
_PLAN_REPORTS = {
    "product": (
        "This is the description of a whole app, or of a large addition to the one in the repository, not of one change. "
        "In `summary` say who it is for, what the first version has to do, what stays for later, and what you assumed "
        "where the description is silent. Keep the first version small enough to be useful soon. "
    ),
    "architect": (
        "This is the architecture of that first version. In `summary` decide the technology, the structure of the "
        "folders, the data, the main parts and how they talk to each other, and how the app is run and tested. Use what the "
        "user asked for and what the repository already has; where nothing says it, take common, well-known pieces and "
        "as few as possible. Give each decision with its reason. "
    ),
}


def _split_limit(deps: GraphDeps, flow: Flow) -> int:
    return int(deps.limits.tickets_per_plan if flow.kind == "plan" else deps.limits.subtickets_per_split)


def _planner_task(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> str:
    before, feedback = state.get("split_output"), _feedback_text(state)
    return (
        _ticket_text(state)
        + "\n\n"
        + _reports_text(state, flow.pre_reports, "Scope and architecture")
        + (f"The list you made before:\n{json.dumps(before, ensure_ascii=False)}\n\n" if before and feedback else "")
        + feedback
        + _join_notes(state, name, "Notes")
        + ("The project has its own checks: leave `checks` empty.\n" if state.get("checks") else
           "The project has no checks yet: give them in `checks`.\n")
        + f"Produce the list of tickets that builds this, {_split_limit(deps, flow)} at most, in the order in which they run."
    )


def _splitter_task(deps: GraphDeps, state: GraphState) -> str:
    return (
        _ticket_text(state)
        + "\n\n"
        + "Why this is being split:\n"
        + str(state.get("split_reason") or "")
        + "\n\n"
        + f"Produce a split of this ticket into at most {int(deps.limits.subtickets_per_split)} subtickets.\n"
        + f"This ticket is at split depth {int(state.get('depth') or 0)} of {int(deps.limits.split_depth)}. "
        + "The subtickets run in the order you list them, one after another, each from the previous one's result."
    )


def _splitter_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    """A read-only splitter turns a ticket the lead could not plan into subticket specs."""
    task = _planner_task(deps, flow, state, name) if flow.kind == "plan" else _splitter_task(deps, state)
    request, result, before, after, session_id, continuations = _run_role(
        deps, flow, state, name, str(state.get("round") or 0), task
    )
    run = _run_entry(request, result, continuations)
    runs = _append_run(state, run)
    counter = _continuations_update(state, session_id, continuations)
    if _tree_changed(before, after):
        return _tree_changed_updates(
            flow, name, {"attempts": _bumped_attempts(state, name), "runs": runs, **counter},
            before, after,
        )
    split = _parse_output(result, Output.SPLIT)
    if result.status is not Status.OK or split is None:
        message = None if result.status is not Status.OK else f"{name} returned an invalid or missing split"
        return {
            **_role_failed_updates(
                flow, state, name, result, message, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    limit = _split_limit(deps, flow)
    subtickets = split.get("subtickets") or []
    if len(subtickets) > limit:
        message = f"{name} returned {len(subtickets)} subtickets, over the limit of {limit}"
        return {
            **_role_failed_updates(
                flow, state, name, result, message, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    return {
        "split_output": split,
        "attempts": _bumped_attempts(state, name),
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "outcome": "ok",
        "last": {"role": name, "kind": "ok"},
        **counter,
    }


def _splitter_session(flow: Flow, state: Mapping[str, Any]) -> str:
    for run in reversed(state.get("runs") or []):
        if isinstance(run, Mapping) and run.get("role") == flow.entry and run.get("session_id"):
            return str(run["session_id"])
    return _session_id(state, flow.entry, str(state.get("round") or 0))


def _child_details(
    parent_id: str, parent_title: str, reason: str,
    subticket: Mapping[str, Any], index: int, total: int, plan: bool = False,
) -> str:
    acceptance = "\n".join(f"- {item}" for item in (subticket.get("acceptance") or []))
    return (
        f"{subticket.get('details') or ''}\n\n"
        "## Acceptance criteria\n\n"
        f"{acceptance}\n\n"
        "--\n"
        + (f"Ticket {index} of {total} of the plan {parent_id} ({parent_title}). The whole plan:\n" if plan else
           f"Subticket {index} of {total} of ticket {parent_id} ({parent_title}), split because:\n") +
        f"{str(reason)[:1500]}"
    )


def _split_retry_updates(flow: Flow, message: str, error: str) -> dict[str, Any]:
    payload = _ask_payload(
        "retry",
        f"{message} Suggested answer: retry or abandon.",
        {"node": flow.terminal, "role": flow.entry, "status": "FAILED", "error": error[:2000]},
    )
    return _ask_update(flow.entry, payload, last={"node": flow.terminal, "kind": "failed"})


def _split_node(deps: GraphDeps, flow: Flow, state: GraphState) -> dict[str, Any]:
    """The terminal: queue the validated subtickets once, through the port, before anything else."""
    children = state.get("split_children")
    if children:
        return {
            "split_children": [dict(c) for c in children],
            "outcome": "split",
            "ask": None,
            "resume_to": None,
            "last": {"node": flow.terminal, "kind": "ok"},
        }
    split_output = state.get("split_output")
    if not isinstance(split_output, Mapping):
        return _split_retry_updates(
            flow,
            "The splitter did not leave a split to queue.",
            "missing split output",
        )
    reason = str(split_output.get("reason") or "")
    subtickets = list(split_output.get("subtickets") or [])
    total = len(subtickets)
    parent_id = str(state["ticket_id"])
    parent_title = str(state.get("title") or "")
    session_id = _splitter_session(flow, state)
    queued: list[dict[str, str]] = []
    for index, subticket in enumerate(subtickets, start=1):
        key = f"split:{session_id}#{index - 1}"
        details = _child_details(parent_id, parent_title, reason, subticket, index, total, flow.kind == "plan")
        try:
            ticket = deps.subtickets.add(
                parent_id, key, str(subticket.get("title") or ""), details,
            )
        except ValueError as exc:
            error = deps.redact(str(exc))
            return _split_retry_updates(
                flow,
                f"Could not queue subticket {index} of {total}: {error}.",
                error,
            )
        queued.append({"id": str(ticket), "title": str(subticket.get("title") or "")})
    return {
        "split_children": queued,
        "outcome": "split",
        "ask": None,
        "resume_to": None,
        "last": {"node": flow.terminal, "kind": "ok"},
    }


def _release_node(deps: GraphDeps, flow: Flow, state: GraphState, role: str) -> dict[str, Any]:
    """A report about the checked result."""
    tree = str(state.get("tree") or "")
    task = _result_report_task(deps, flow, state, role)
    return _run_report(deps, flow, state, role, tree[:12], task, expected_tree=tree)


def _result_report_task(deps: GraphDeps, flow: Flow, state: GraphState, role: str) -> str:
    return (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(state.get("plan"))
        + "\n\n"
        + _checks_text(state)
        + "\n\n"
        + _files_text(deps, _ws(state), state)
        + "\n\n"
        + _reports_text(state, flow.pre_reports)
        + _feedback_text(state)
        + _join_notes(state, role, "Notes")
        + f"Produce your {flow.role(role)} report."
    )


def _run_report(
    deps: GraphDeps, flow: Flow, state: GraphState, role: str, key: str, task: str,
    *, expected_tree: str | None = None,
) -> dict[str, Any]:
    request, result, before, after, session_id, continuations = _run_role(deps, flow, state, role, key, task)
    run = _run_entry(request, result, continuations)
    runs = _append_run(state, run)
    counter = _continuations_update(state, session_id, continuations)
    if _tree_changed(before, after) or (expected_tree is not None and before != expected_tree):
        return _tree_changed_updates(
            flow, role, {"attempts": _bumped_attempts(state, role), "runs": runs, **counter},
            before, after,
        )
    report = _parse_output(result, deps.roles[role].output)
    if result.status is not Status.OK or report is None:
        message = None if result.status is not Status.OK else f"{role} returned an invalid or missing report"
        return {
            **_role_failed_updates(
                flow, state, role, result, message, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    reports = {k: dict(v) for k, v in (state.get("reports") or {}).items()}
    reports[role] = {"tree": before, "report": report}
    return {
        "reports": reports,
        "attempts": _bumped_attempts(state, role),
        "follow_ups": _add_followups(deps, state, session_id, report),
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "outcome": "ok",
        "last": {"role": role, "kind": "ok"},
        **counter,
    }


def _can_split(deps: GraphDeps, state: Mapping[str, Any]) -> bool:
    return int(state.get("depth") or 0) < int(deps.limits.split_depth)


def _too_big_text(deps: GraphDeps, state: Mapping[str, Any]) -> str:
    said = state.get("too_big")
    if not said:
        return ""
    parts = "".join(f"\n- {part}" for part in said.get("parts") or [])
    return (
        "The agent that writes the code read the repository with your earlier plan and says that the ticket is too big "
        f"for one agent. No file was changed. It is its opinion; you decide.\nWhy: {said.get('why')}\n"
        + (f"Parts it sees:{parts}\n" if parts else "")
        + ("Set `split` if you agree. If you do not, plan it as one ticket and say in `build_task` where to start; it "
           "cannot send the ticket back again.\n\n" if _can_split(deps, state) else
           "This ticket cannot be split any further: plan it as one ticket and say in `build_task` in which order to "
           "do it.\n\n")
    )


def _sent_back(deps: GraphDeps, flow: Flow, state: Mapping[str, Any], report: Mapping[str, Any]) -> bool:
    """Whether the lead has to look again at a ticket that is too big. Subtickets start from the integration branch,
    so never when something is already written."""
    return bool(
        report.get("too_big") and not state.get("too_big")
        and flow.kind == "work" and flow.roles.get(flow.entry) == "lead"
        and not deps.workspace.diff(_ws(state), max_chars=1000).files
    )


def _build_task(deps: GraphDeps, flow: Flow, state: GraphState, key: str) -> str:
    plan = state.get("plan") or {}
    return (
        _ticket_text(state)
        + "\n\n"
        + "Plan:\n"
        + _plan_text(plan)
        + "\n\n"
        + _reports_text(state, flow.pre_reports, "Reports from product, architect and design")
        + _feedback_text(state, "Feedback from earlier rounds")
        + _join_notes(state, key, "Notes")
        + ("The lead knows that you found this ticket too big, and decided that it is done as one: do not set `too_big` "
           "again.\n\n" if state.get("too_big") else "")
        + "Check git_diff first; the worktree may hold partial work. Do not redo finished work. "
        "Do not commit; make the changes in the worktree."
    )


def _build_node(
    deps: GraphDeps, state: GraphState, key: str = "build", flow: Flow | None = None,
) -> dict[str, Any]:
    flow = flow or classic()
    new_round = int(state.get("round") or 0) + 1
    round_limit = int(state.get("round_limit") or _rounds(deps, flow))
    if new_round > round_limit:
        last = _last_feedback(state)
        last_line = f" Last feedback: {last}" if last else ""
        payload = _ask_payload(
            "round_limit",
            f"Build round limit reached ({round_limit}).{last_line} "
            "Answer with guidance to grant another set of rounds, or 'abandon'.",
            {"round": new_round, "limit": round_limit, "last_feedback": last},
        )
        return _ask_update(key, payload, round=new_round, last={"role": key, "kind": "limit"})

    builders = [str(b) for b in state.get("builders") or []]
    if flow.agent(key) not in builders:
        builders.append(flow.agent(key))
    base_updates: dict[str, Any] = {
        "round": new_round,
        "builders": builders,
        # What was said about the old tree is over; what was said about the task is not.
        "reports": {k: dict(v) for k, v in (state.get("reports") or {}).items() if k in flow.pre_reports},
        "commit_error": None,
        "commit_refusals": 0,
        "worktree_repair": False,
        **_back_to_checks(),
    }
    task = _build_task(deps, flow, state, key)
    request, result, _before, _after, session_id, continuations = _run_role(
        deps, flow, state, key, str(new_round), task
    )
    run = _run_entry(request, result, continuations)
    runs = _append_run(state, run)
    counter = _continuations_update(state, session_id, continuations)
    report = _parse_output(result, Output.REPORT)
    if result.status is not Status.OK or report is None:
        message = None if result.status is not Status.OK else f"{key} returned an invalid or missing report"
        return {
            **_role_failed_updates(
                flow, state, key, result, message, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **base_updates,
            **counter,
        }
    if _stepwise(deps):
        # Whoever judges the merge has to know what was dropped, and why.
        base_updates["reports"] = {**base_updates["reports"], key: {"tree": None, "report": report}}
    if _sent_back(deps, flow, state, report):
        # Nothing was built: the round is not spent.
        base_updates.update(too_big=dict(report["too_big"]), redirect=flow.entry, round=new_round - 1)
    return {
        **base_updates,
        "builder_report": report,
        "attempts": _bumped_attempts(state, key),
        "follow_ups": _add_followups(deps, state, session_id, report),
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "outcome": "ok",
        "last": {"role": key, "kind": "ok"},
        **counter,
    }


def _run_checks(
    deps: GraphDeps, state: Mapping[str, Any], ws: WorkspaceInfo, tree: str, configured: Sequence[str],
    *, untouched: bool = False,
) -> tuple[CommandResult | None, dict[str, Any] | None]:
    """The result, and why the checks cannot run here when that is the reason. With `untouched` the tree is
    the one the ticket starts from, and there is no result when it is known that they can run."""
    script = "set -e\n" + "".join(f"(\n{command}\n)\n" for command in configured)
    look = None
    with deps.workspace.export(ws, tree) as exported:
        root = Path(exported)
        if deps.rescue is not None:
            key = deps.rescue.allowed(root)
            if key is not None:
                # What installs the dependencies runs next to the code the ticket started from, never an agent's:
                # of the ticket it takes only which packages to install.
                with deps.workspace.export(ws, ws.base_sha) as base:
                    made = deps.rescue.prepare(Path(base), root, key)
                deps.rescue.used(key)
                if made is not None and made.exit_code != 0:
                    look = deps.rescue.look(root, configured, lambda: deps.workspace.export(ws, ws.base_sha))
                    detail = "timeout" if made.timed_out else ""
                    return made, {"cause": "prepare", "detail": detail, "changes": deps.rescue.offer(look)}
            look = deps.rescue.look(root, configured, lambda: deps.workspace.export(ws, ws.base_sha))
            if untouched and look.known and state.get("checks_proposed"):
                look = replace(look, known=None)            # known to fail: the proposed checks have to pass
            if untouched and look.known is not None:
                return None, None
        result = deps.checks.run(script, root, Access.WRITE, int(deps.check_timeout_s))
    if look is None or deps.rescue is None or (result.exit_code is None and not result.timed_out):
        return result, None
    if result.exit_code == 0 and not result.timed_out:
        deps.rescue.remember(look)
        return result, None
    stop = deps.rescue.cause(look, result)
    if stop is not None and look.refused:
        stop["refused"] = list(look.refused)
    if stop is None and untouched:
        deps.rescue.remember(look, result)
    return result, stop


def _not_started(deps: GraphDeps, configured: Sequence[str], result: CommandResult) -> dict[str, Any]:
    output = deps.redact(str(result.output or ""))
    error = deps.redact(str(result.error or "")) or output or "unknown error"
    return _ask_payload(
        "check_unavailable",
        f"Checks could not start: {json.dumps(error[:1000])}. Suggested answer: retry.",
        {
            "commands": list(configured), "error": error[:2000], "output": output[:2000],
            "settings": rescue.project_settings(getattr(deps.rescue, "project", None)),
        },
    )


_BLOCKED_TEXT = {
    "dependencies": "the packages of the project are not here and the checks have no network",
    "tool": "a program they need is not available",
    "timeout": "they did not finish before the time limit",
    "nested": "they need their own sandbox or container, which this one does not allow",
    "prepare": "the packages of the project could not be downloaded",
    "proposed": "the checks that were proposed finish, but fail on the code as it was before the ticket",
    "same": "they fail exactly as they did before the ticket changed anything",
}


def _blocked(
    deps: GraphDeps, configured: Sequence[str], result: CommandResult, stop: Mapping[str, Any], *, before_build: bool,
) -> dict[str, Any]:
    output = deps.redact(str(result.output or result.error or ""))
    changes = [dict(c) for c in stop["changes"]]
    return _ask_payload(
        "checks_blocked", f"The checks cannot run here: {_BLOCKED_TEXT[stop['cause']]}.",
        {
            "cause": stop["cause"], "detail": deps.redact(str(stop["detail"])), "commands": list(configured),
            "output": _head_tail(output, 4000), "before_build": before_build, "given": changes, "changes": changes,
            "settings": rescue.project_settings(getattr(deps.rescue, "project", None)),
            # The factory does not install from these files of the ticket: they could run a command with network.
            **({"refused_files": stop["refused"]} if stop.get("refused") else {}),
        },
    )


def _stage(deps: GraphDeps, state: Mapping[str, Any], name: str) -> None:
    deps.recorder.event(
        "stage", {"node": name, "round": int(state.get("round") or 0)}, ticket_id=str(state["ticket_id"]),
    )


def _precheck_node(deps: GraphDeps, state: GraphState, flow: Flow) -> dict[str, Any]:
    """Can the checks run here at all? Asked on the untouched code, before any agent spends a turn."""
    done = {"ask": None, "resume_to": None, "outcome": "ok", "last": {"node": "precheck", "kind": "ok"}}
    configured = [str(c) for c in (state.get("checks") or [])]
    if deps.rescue is None or not configured or flow.checks is None:
        return done
    ws = _ws(state)
    _stage(deps, state, "precheck")
    result, stop = _run_checks(deps, state, ws, ws.base_sha, configured, untouched=True)
    if result is None:
        return done
    if stop is not None:
        payload = _blocked(deps, configured, result, stop, before_build=True)
    elif result.exit_code is None and not result.timed_out:
        payload = _not_started(deps, configured, result)
    elif state.get("checks_proposed") and result.exit_code != 0:
        # The fix did not lead to checks that can pass. No builder can help with that.
        payload = _blocked(deps, configured, result, {"cause": "proposed", "detail": "", "changes": []}, before_build=True)
    else:
        return done
    return _ask_update("precheck", payload, last={"node": "precheck", "kind": payload["kind"]})


DIAGNOSIS_TURNS = 24
DIAGNOSIS_TIMEOUT_S = 600


def _ways_on(deps: GraphDeps, state: Mapping[str, Any], flow: Flow, kind: str, resume_to: str) -> dict[str, Any]:
    """For autofix.py: the tree, to tell whether a repair moved the ticket, and which other ways of working are left."""
    try:
        ws = _ws(state)
        tree, empty = deps.workspace.snapshot(ws), not deps.workspace.diff(ws, max_chars=1000).files
    except WorkspaceError:
        return {}
    stuck = resume_to in flow.writers and kind not in ("checks_blocked", "check_unavailable")
    after = int(getattr(deps.roles[resume_to], "escalate_after", 2)) if stuck else 0
    return {
        "tree": tree,
        "stronger": stuck and not state.get("stronger") and int(state.get("rejections") or 0) < after
        and deps.escalated_harness_for(resume_to) is not None,
        # Subtickets start from the integration branch: what is already written would stay behind.
        "split": stuck and empty and flow.kind == "work" and flow.roles.get(flow.entry) == "lead"
        and _can_split(deps, state),
    }


def _diagnose_node(deps: GraphDeps, state: GraphState, flow: Flow) -> dict[str, Any]:
    """An agent that only reads says why the ticket stopped. Once per stop; it never applies anything."""
    ask = dict(state.get("ask") or {})
    context = dict(ask.get("context") or {})
    given = [dict(c) for c in context.get("given") or []]
    kind = str(ask.get("kind") or "")
    resume_to = str(state.get("resume_to") or "")

    def end(**found: Any) -> dict[str, Any]:
        return {
            "ask": {**ask, "context": {
                **context, "given": given, "changes": given, "auto": _ways_on(deps, state, flow, kind, resume_to), **found,
            }},
            "resume_to": state.get("resume_to"), "last": {"node": "diagnose", "kind": kind},
        }

    helper = deps.rescue
    if helper is None:
        return end(diagnosis={"error": "not available"})
    # Before any build the reason is in the project, not in the ticket: one diagnosis serves all its tickets.
    shared = kind == "checks_blocked" and bool(context.get("before_build"))
    checks = [str(c) for c in state.get("checks") or []]
    look = None
    try:
        ws = _ws(state)
        # A ticket that starts again keeps what its agents wrote, and the diagnosis reads that folder.
        shared = shared and not deps.workspace.diff(ws, max_chars=1000).files
        with deps.workspace.export(ws, ws.base_sha if shared else deps.workspace.snapshot(ws)) as exported:
            look = helper.look(Path(exported), checks, lambda: deps.workspace.export(ws, ws.base_sha))
    except WorkspaceError:
        pass                # the explanation still counts; only the dependencies cannot be offered

    def told(output: Mapping[str, Any]) -> dict[str, Any]:
        changes = helper.changes(
            kind, given, Diagnosis.model_validate(output), checks, look,
            # Only where some agent will read it, and only about this ticket.
            can_guide=not shared and (
                resume_to == "precheck" or (resume_to == flow.checks and flow.fixer is not None)
                or flow.is_agent(resume_to) or resume_to in flow.groups
            ),
        )
        return end(diagnosis={k: output.get(k) for k in ("what", "why", "checks_note")}, changes=changes)

    again = context.pop("again", False)         # the user asked for another look
    if shared and not again and look is not None and (known := helper.recall(look, ws.base_sha, context)) is not None:
        return end(diagnosis=known) if "error" in known else told(known)
    _stage(deps, state, "diagnose")
    keys = sorted(deps.roles, key=lambda k: (k != "lead", deps.roles[k].access is Access.WRITE))
    key = keys[0]
    recent = [str(f) for f in state.get("feedback") or []][-3:]
    task = "\n\n".join(part for part in (
        f"Write for a person who reads {'Spanish (rioplatense, voseo)' if helper.language == 'es' else 'English'}.",
        f"The ticket stopped with this: {ask.get('question')}",
        "Details:\n" + json.dumps(
            {k: v for k, v in context.items() if k not in ("given", "changes", "diagnosis")},
            ensure_ascii=False, indent=2,
        )[:12_000],
        "Changes that will be offered anyway:\n" + json.dumps(given, ensure_ascii=False) if given else "",
        "Current checks:\n" + "\n".join(f"- {c}" for c in checks) if checks else "No checks are configured.",
        helper.settings_text(),
        rescue.facts(Path(str(state["ws_path"]))) if kind in ("checks_blocked", "check_unavailable") else "",
        rescue.measured(str(context.get("output") or ""), int(deps.check_timeout_s))
        if context.get("cause") == "timeout" else "",
        "This happened before any work, on the code as it is. Write about the project, not about one ticket: the same "
        "answer is shown for every ticket that stops here, and `guidance` is not used." if shared else _ticket_text(state),
        "Plan:\n" + _plan_text(state.get("plan")) if state.get("plan") else "",
        _checks_text(state) if state.get("checks_result") else "",
        "Last feedback for the agent that writes the code:\n" + "\n\n".join(recent) if recent else "",
        _reports_text(state, tuple(sorted(state.get("reports") or {})), "Reports").strip(),
        f"Find out why and finish with your diagnosis. You have {DIAGNOSIS_TURNS} turns in all: use about ten, and finish "
        "with what you know rather than run out of them.",
    ) if part)
    session = f"{state['ticket_id']}-g{state['generation']}-diagnose-{int(state.get('steps') or 0)}"
    request = RoleRequest(
        ticket_id=str(state["ticket_id"]), role=key, instructions=helper.prompt, task=deps.redact(task),
        cwd=Path(str(state["ws_path"])), access=Access.READ, output=Output.DIAGNOSIS, session_id=session,
        model=deps.model_for(key), timeout_s=DIAGNOSIS_TIMEOUT_S, max_turns=DIAGNOSIS_TURNS,
    )
    deps.recorder.run_started(
        key=session, ticket_id=request.ticket_id, generation=int(state["generation"]), node="diagnose",
        agent=flow.agent(key), role=flow.role(key), round=int(state.get("round") or 0), tree=state.get("tree"),
    )
    result = _redact_result(deps, deps.harness_for(key).run(request))
    output = _parse_output(result, Output.DIAGNOSIS)
    error = None if output is not None else str(result.error or "the agent gave no valid diagnosis")
    deps.recorder.run_finished(
        session, state="ok" if output is not None else _RUN_STATE.get(result.status, "failed").replace("ok", "failed"),
        model=result.model, handovers=result.handovers, output=output, error=error, usage=result.usage,
    )
    runs = _append_run(state, _run_entry(request, result))
    if output is None:
        failed = {"error": deps.redact(str(error))[:500]}
        if shared and look is not None:
            helper.keep(look, ws.base_sha, context, failed)
        return {**end(diagnosis=failed), "runs": runs}
    if shared and look is not None:
        helper.keep(look, ws.base_sha, context, output)
    return {**told(output), "runs": runs}


def _checks_node(deps: GraphDeps, state: GraphState, flow: Flow) -> dict[str, Any]:
    ws = _ws(state)
    limits = deps.limits
    lost = _lost_merge(deps, flow, state, "checks")
    if lost is not None:
        return lost
    tree = deps.workspace.snapshot(ws)
    diff = deps.workspace.diff(ws, max_chars=int(limits.max_diff_chars))
    # A merge may come out equal to the target, and its parts were reviewed one by one, whatever their size.
    merge = flow.kind == "merge"
    if not diff.files and not merge:
        explained, report = _builder_explanation(state.get("builder_report"))
        ran = (
            "the configured checks did not run"
            if state.get("checks") else "no checks are configured, so none ran"
        )
        payload = _ask_payload(
            "no_changes",
            "No changed files: nothing to land. The builder finished without changing any file and "
            f"{ran}. {explained} Say what to change: answering starts another build round, or 'abandon'.",
            {"ticket_id": state["ticket_id"], "report": report},
        )
        return _ask_update(str(flow.fixer), payload, last={"node": "checks", "kind": "no_changes"})
    over_limit = bool(diff.truncated) or len(diff.text) > int(limits.max_diff_chars)
    if over_limit and (not merge or _stepwise(deps)) and state.get("large_diff_consent_tree") != tree:
        payload = _ask_payload(
            "diff_too_large",
            f"Diff exceeds {limits.max_diff_chars} characters ({len(diff.text)} chars, "
            f"truncated={bool(diff.truncated)}). Reply to consent to review this large diff, or 'abandon'.",
            {
                "tree": tree,
                "files": _shown_files(deps, diff.files),
                "chars": len(diff.text),
                "limit": int(limits.max_diff_chars),
                "truncated": bool(diff.truncated),
            },
        )
        return _ask_update(str(flow.checks), payload, last={"node": "checks", "kind": "diff_too_large"})

    configured = [str(c) for c in (state.get("checks") or [])]
    stop: dict[str, Any] | None = None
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
        command_result, stop = _run_checks(deps, state, ws, tree, configured)
        assert command_result is not None
        raw_output = deps.redact(str(command_result.output or ""))
        raw_error = deps.redact(str(command_result.error or ""))
        if stop is None and command_result.exit_code is None and not command_result.timed_out:
            return _ask_update(
                str(flow.checks), _not_started(deps, configured, command_result),
                last={"node": "checks", "kind": "check_unavailable"},
            )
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

    deps.recorder.event("checks", {
        "passed": bool(passed), "exit_code": checks_result["exit_code"], "timed_out": checks_result["timed_out"],
        "commands": configured, "output": checks_result["output"],
    }, ticket_id=str(state["ticket_id"]))
    if stop is not None:
        return _ask_update(
            str(flow.checks), _blocked(deps, configured, command_result, stop, before_build=False),
            checks_result=checks_result, last={"node": "checks", "kind": "checks_blocked"},
        )
    updates: dict[str, Any] = {
        "tree": tree,
        "checked_tree": tree,
        "checks_result": checks_result,
        "ask": None,
        "resume_to": None,
        "outcome": "pass" if passed else "fail",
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


def _verifier_task(deps: GraphDeps, flow: Flow, state: GraphState, role: str) -> str:
    ws = _ws(state)
    base = flow.role(role)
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
        + _reports_text(state, flow.pre_reports, "Reports from product, architect and design")
        + (_reports_text(state, flow.post_reports, "Release report") if base == "review" else "")
        + (
            _reports_text(state, tuple(sorted(flow.writers)), "Report of the merge resolution")
            if _stepwise(deps) else ""
        )
        + _feedback_text(state)
        + _join_notes(state, role, "Notes")
        + f"Judge the current snapshot and return your {base} verdict."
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
            "outcome": "again",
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


def _read_verdict(result: RoleResult) -> tuple[dict[str, Any] | None, str]:
    """The verdict, or why it does not count."""
    verdict = _parse_output(result, Output.VERDICT)
    if verdict is None:
        return None, "missing or invalid verdict output"
    if verdict.get("verdict") == "accept" and not _is_accept(verdict):
        return None, "accept verdict lists blocker/major findings"
    return verdict, ""


def _verdict_node(deps: GraphDeps, flow: Flow, state: GraphState, role: str) -> dict[str, Any]:
    expected_tree = state.get("tree")
    if not isinstance(expected_tree, str) or not expected_tree:
        payload = _ask_payload(
            "invalid_verdict",
            f"{role} cannot judge a ticket without a current snapshot. Suggested answer: retry.",
            {"role": role, "error": "missing tree"},
        )
        return _ask_update(role, payload, last={"role": role, "kind": "invalid"})
    task = _verifier_task(deps, flow, state, role)
    request, result, before, after, session_id, continuations = _run_role(
        deps, flow, state, role, expected_tree[:12], task
    )
    run = _run_entry(request, result, continuations)
    runs = _append_run(state, run)
    counter = _continuations_update(state, session_id, continuations)
    if before != expected_tree or _tree_changed(before, after):
        return _tree_changed_updates(
            flow, role, {"attempts": _bumped_attempts(state, role), "runs": runs, **counter},
            before, after,
        )
    if result.status is not Status.OK:
        return {
            **_role_failed_updates(
                flow, state, role, result, run=run, runs=runs,
                continuations=continuations, turns=request.max_turns,
            ),
            **counter,
        }
    verdict, problem = _read_verdict(result)
    if verdict is None:
        return {
            **_invalid_verdict_updates(deps, state, role, problem, run=run, runs=runs),
            **counter,
        }
    verdicts = {k: dict(v) for k, v in (state.get("verdicts") or {}).items()}
    verdicts[role] = {"tree": expected_tree, "verdict": verdict}
    accepted = _is_accept(verdict)
    updates: dict[str, Any] = {
        "verdicts": verdicts,
        "invalid": {**(state.get("invalid") or {}), role: 0},
        "attempts": _bumped_attempts(state, role),
        "follow_ups": _add_followups(deps, state, session_id, verdict),
        "runs": runs,
        "ask": None,
        "resume_to": None,
        "outcome": "accept" if accepted else "reject",
        "last": {"role": role, "kind": "accept" if accepted else "reject"},
        **counter,
    }
    if not accepted:
        updates["feedback"] = [*(state.get("feedback") or []), _format_findings(role, verdict)]
        updates["rejections"] = int(state.get("rejections") or 0) + 1
    elif flow.role(role) == "review":
        updates["approved_tree"] = expected_tree
    return updates


def _group_node(deps: GraphDeps, flow: Flow, state: GraphState, group: str) -> dict[str, Any]:
    """Several read-only agents judge the same tree at the same time.

    One LangGraph node, not a fan-out: a user's answer, a lost provider or a reject then has one place to
    be decided. A crash runs the node again with the same session ids, and members that had finished
    return their stored result without a model call.
    """
    ws = _ws(state)
    tree = str(state.get("tree") or "")
    members = [m for m in flow.groups[group] if not _agent_done(flow, m, state)]
    before = deps.workspace.snapshot(ws)
    if before != tree:
        return _tree_changed_updates(flow, group, {}, tree, before, roles=members)
    requests = {}
    for m in members:
        verdict_role = flow.output(m) is Output.VERDICT
        task = _verifier_task(deps, flow, state, m) if verdict_role else _result_report_task(deps, flow, state, m)
        requests[m] = _request(deps, state, m, tree[:12], task)

    done: queue.Queue[tuple[str, tuple[RoleResult, int] | BaseException]] = queue.Queue()

    def run(member: str) -> None:
        try:
            done.put((member, _execute(deps, flow, state, requests[member])))
        except BaseException as exc:  # handed to the main thread, which decides
            done.put((member, exc))

    # Daemon threads: SIGTERM must end the worker at once, not after the slowest model.
    for m in members:
        threading.Thread(target=run, args=(m,), name=f"member-{m}", daemon=True).start()
    ended = dict(done.get() for _ in members)
    results: dict[str, RoleResult] = {}
    counts: dict[str, int] = {}
    for m in members:
        value = ended[m]
        if isinstance(value, BaseException):
            raise value
        results[m], counts[m] = value

    after = deps.workspace.snapshot(ws)
    runs = [dict(r) for r in state.get("runs") or []]
    continuation_updates: dict[str, Any] = {}
    for m in members:
        runs = _append_run(
            {"runs": runs}, _run_entry(requests[m], results[m], counts[m]),
        )
        continuation_updates = _continuations_update(
            {**state, **continuation_updates}, requests[m].session_id, counts[m],
        )
    if after != before:
        return _tree_changed_updates(
            flow, group,
            {"attempts": _bumped_attempts(state, *members), "runs": runs, **continuation_updates},
            before, after, roles=members,
        )

    verdicts = {k: dict(v) for k, v in (state.get("verdicts") or {}).items()}
    reports = {k: dict(v) for k, v in (state.get("reports") or {}).items()}
    invalid = dict(state.get("invalid") or {})
    follow_ups = {"follow_ups": state.get("follow_ups")}
    rejected: list[str] = []
    problems: dict[str, str] = {}
    failed: dict[str, str] = {}
    failed_status: dict[str, str] = {}
    for m in members:
        result = results[m]
        if result.status is Status.LIMIT:
            continue
        if result.status is not Status.OK:
            failed_status[m] = _failure_status(result)
            if result.status is Status.TURNS:
                failed[m] = _turn_limit_text(m, requests[m].max_turns, counts[m])
            else:
                failed[m] = str(result.error or result.text or "no result")
            continue
        if flow.output(m) is Output.VERDICT:
            output, problem = _read_verdict(result)
            if output is None:
                problems[m] = problem
                continue
            verdicts[m] = {"tree": tree, "verdict": output}
            invalid[m] = 0
            if not _is_accept(output):
                rejected.append(_format_findings(m, output))
        else:
            output = _parse_output(result, Output.REPORT)
            if output is None:
                failed[m] = "invalid or missing report"
                continue
            reports[m] = {"tree": tree, "report": output}
        follow_ups["follow_ups"] = _add_followups(
            deps, {**state, **follow_ups}, requests[m].session_id, output,
        )
    limited = [m for m in members if results[m].status is Status.LIMIT]
    if limited and not rejected:
        raise ProvidersUnavailable(
            "; ".join(_limit_reason(deps, m, results[m]) for m in limited),
            permanent=any(bool(getattr(results[m], "permanent", False)) for m in limited),
        )
    updates: dict[str, Any] = {
        "verdicts": verdicts,
        "reports": reports,
        "invalid": invalid,
        "attempts": _bumped_attempts(state, *members),
        "runs": runs,
        **follow_ups,
        **continuation_updates,
    }
    if rejected:
        # One reject is enough. What the others could not say, they say about the next tree.
        return {
            **updates,
            "feedback": [*(state.get("feedback") or []), "\n\n".join(rejected)],
            "rejections": int(state.get("rejections") or 0) + 1,
            "ask": None,
            "resume_to": None,
            "outcome": "reject",
            "last": {"role": group, "kind": "reject"},
        }
    if failed:
        lines = "; ".join(
            text[:500] if results[m].status is Status.TURNS
            else f"{m} {results[m].status.value.upper()}: {text[:500]}"
            for m, text in failed.items()
        )
        member_status = [failed_status.get(m, _failure_status(results[m])) for m in failed]
        status = member_status[0] if len(set(member_status)) == 1 else "/".join(dict.fromkeys(member_status))
        payload = _ask_payload(
            "retry",
            f"{lines}. Suggested answer: retry (only these run again) or abandon.",
            {"role": next(iter(failed)), "roles": list(failed), "node": group, "status": status,
             "error": lines[:2000]},
        )
        return _ask_update(group, payload, **updates, last={"role": group, "kind": "failed"})
    if problems:
        for m in problems:
            invalid[m] = int(invalid.get(m, 0)) + 1
        if all(invalid[m] <= 1 for m in problems):
            return {
                **updates, "ask": None, "resume_to": None, "outcome": "again",
                "last": {"role": group, "kind": "invalid"},
            }
        text = "; ".join(f"{m}: {problem}" for m, problem in problems.items())
        payload = _ask_payload(
            "invalid_verdict",
            f"Invalid verdict twice ({text[:1000]}). Suggested answer: retry (new session) or abandon.",
            {"role": next(iter(problems)), "roles": list(problems), "node": group, "error": text[:2000]},
        )
        return _ask_update(group, payload, **updates, last={"role": group, "kind": "invalid"})
    if any(flow.roles[m] == "review" and _accepted(updates, m, tree) for m in flow.groups[group]):
        updates["approved_tree"] = tree
    return {
        **updates, "ask": None, "resume_to": None, "outcome": "accept",
        "last": {"role": group, "kind": "accept"},
    }


def _condition_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    test = flow.nodes[name].test
    wanted = test.value if isinstance(test.value, list) else []
    if test.field in ("template", "priority"):
        yes = state.get(test.field) in wanted
    elif test.field == "planned":
        yes = bool(_plan_roles(state) & set(wanted))
    elif test.field == "round":
        yes = int(state.get("round") or 0) > int(test.value)
    else:
        diff = deps.workspace.diff(_ws(state), max_chars=int(deps.limits.max_diff_chars))
        if test.field == "changed_files":
            yes = any(fnmatchcase(str(f), pattern) for f in diff.files for pattern in wanted)
        else:
            yes = bool(diff.truncated) or len(diff.text) > int(test.value)
    result = "yes" if yes else "no"
    return {"outcome": result, "ask": None, "resume_to": None, "last": {"node": name, "kind": result}}


def _question_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    if name in (state.get("answers") or {}):
        return {"outcome": "answered", "ask": None, "resume_to": None, "last": {"node": name, "kind": "ok"}}
    payload = _ask_payload("question", flow.nodes[name].text, {"node": name})
    return _ask_update(name, payload, last={"node": name, "kind": "question"})


def _plan_approval(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    """The user reads the list of tickets once, before any of them exists."""
    tree = deps.workspace.snapshot(_ws(state))
    if _approved(state, tree):
        return {"outcome": "approved", "ask": None, "resume_to": None, "last": {"node": name, "kind": "ok"}}
    split = state.get("split_output") or {}
    payload = _ask_payload(
        "approval", "The plan is ready. Accept it to queue its tickets, or say what to change.",
        {"tree": tree, "node": name, "files": [], "plan": {
            "reason": split.get("reason"), "checks": [] if state.get("checks") else list(split.get("checks") or []),
            "tickets": [dict(t) for t in split.get("subtickets") or []],
        }},
    )
    return _ask_update(name, payload, last={"node": name, "kind": "approval"})


def _approval_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    """The user's decision, bound to one tree. The answer comes back here and the tree is read again."""
    if flow.kind == "plan":
        return _plan_approval(deps, flow, state, name)
    ws = _ws(state)
    tree = state.get("tree")
    if not tree or deps.workspace.snapshot(ws) != tree:
        return {
            **_back_to_checks(), "redirect": flow.checks, "ask": None, "resume_to": None,
            "last": {"node": name, "kind": "tree_changed"},
        }
    if _approved(state, tree):
        return {"outcome": "approved", "ask": None, "resume_to": None, "last": {"node": name, "kind": "ok"}}
    diff = deps.workspace.diff(ws, max_chars=int(deps.limits.max_diff_chars))
    payload = _ask_payload(
        "approval",
        "The result is ready. Answer 'approve' to integrate it, 'abandon', or say what to change.",
        {"tree": tree, "files": _shown_files(deps, diff.files), "node": name},
    )
    return _ask_update(name, payload, last={"node": name, "kind": "approval"})


def _stepwise(deps: GraphDeps) -> bool:
    """Is this a merge of branches that nobody reviewed? They go one at a time, each with its own review."""
    return bool(getattr(deps.workspace, "stepwise", False))


def _next_step(deps: GraphDeps, state: Mapping[str, Any]) -> MergeStep | None:
    """The branch that is still missing in the ticket's HEAD. Git says so, not a counter."""
    return deps.workspace.merge_step(_ws(state)) if _stepwise(deps) else None


def _step_updates(deps: GraphDeps, flow: Flow, state: Mapping[str, Any], step: MergeStep) -> dict[str, Any]:
    """A new branch starts with all its rounds. `attempts` goes on: it keeps the session ids apart."""
    return {
        "merge_step": step.public(), "plan": dict(step.plan),
        "round": 0, "round_limit": _rounds(deps, flow),
        "conflict_round": 0, "conflict_limit": int(deps.limits.conflict_rounds),
        "tree": None, "checked_tree": None, "approved_tree": None, "checks_result": None,
        "verdicts": {}, "reports": {}, "feedback": [], "notes": {}, "invalid": {},
        "approval": None, "rejections": 0, "commit_sha": None, "commit_error": None, "commit_refusals": 0,
        "large_diff_consent_tree": None, "worktree_repair": False,
    }


def _shown_files(deps: GraphDeps, files: Iterable[str]) -> list[str]:
    """The branches of a stepwise merge come from anywhere, and so do the names of their files."""
    return [shown(str(f)) if _stepwise(deps) else str(f) for f in files]


def _lost_merge(deps: GraphDeps, flow: Flow, state: Mapping[str, Any], node: str) -> dict[str, Any] | None:
    """Back to the merge node when the merge of this step is gone: committing without it would be a plain commit
    with the message of the merge, and then the branch would be merged again."""
    step = state.get("merge_step")
    if not _stepwise(deps) or not step or deps.workspace.has_merge(_ws(state), step["sha"]):
        return None
    return {"redirect": flow.entry, "ask": None, "resume_to": None, "last": {"node": node, "kind": "merge_lost"}}


def _landing_sync(deps: GraphDeps, state: GraphState, flow: Flow) -> dict[str, Any]:
    """After a commit: the next branch of a stepwise merge, or the last look at the integration branch."""
    if not _stepwise(deps):
        return _sync_node(deps, state, flow)
    done = {"ask": None, "resume_to": None}
    if _next_step(deps, state) is not None:
        return {**done, "outcome": "next", "last": {"node": "sync", "kind": "next"}}
    # It merges nothing here, not even what the user commits right now: that is a step, with its own review.
    if deps.workspace.snapshot(_ws(state)) != state.get("checked_tree"):
        return {**done, "outcome": "changed", "checks_mode": "review", "last": {"node": "sync", "kind": "changed"}}
    return {**done, "outcome": "ok", "last": {"node": "sync", "kind": "up_to_date"}}


def _merge_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    """Entry of a merge ticket: bring the user's branch into the integration branch, in the worktree."""
    step = _next_step(deps, state)
    fresh: dict[str, Any] = {} if step is None else _step_updates(deps, flow, state, step)
    if step is not None and step.kind == "destination":
        moved = int(state.get("moved_rounds") or 0) + 1
        fresh["moved_rounds"] = moved
        if moved > SYNC_MOVED_MAX:
            payload = _ask_payload(
                "moved_limit", f"The destination moved {moved} times while its merge was being reviewed. "
                "Suggested answer: retry or abandon.", {"count": moved, "node": name},
            )
            return _ask_update(name, payload, **fresh, last={"node": name, "kind": "moved_limit"})
    current: Any = {**state, **fresh}
    try:
        updates = {**fresh, **_sync_node(deps, current, flow, step)}
    except MergeStepError:
        raise
    except WorkspaceError as exc:
        # With the state of this step: the question, the resolver and the commit are about this branch.
        if step is None:
            raise
        if isinstance(exc, WorktreeRepairable) and flow.fixer is not None:
            return {**fresh, **_worktree_repair_updates(current, exc, deps.redact)}
        return {**fresh, **_workspace_error_updates(name, current, exc, deps.redact)}
    updates["checks_mode"] = "review"
    if updates.get("outcome") in ("ok", "changed"):
        updates["outcome"] = "clean"
    return updates


def _report_end_node(deps: GraphDeps, flow: Flow, state: GraphState, name: str) -> dict[str, Any]:
    """End of a research ticket: it may not leave a change behind."""
    ws = _ws(state)
    tree = deps.workspace.snapshot(ws)
    diff = deps.workspace.diff(ws, max_chars=1000)
    if diff.files:
        payload = _ask_payload(
            "tree_changed", TREE_CHANGED_QUESTION,
            {"role": name, "tree_before": state.get("tree"), "tree_after": tree},
        )
        return _ask_update(name, payload, last={"node": name, "kind": "tree_changed"})
    return {
        "reported_tree": tree, "outcome": "reported", "ask": None, "resume_to": None,
        "last": {"node": name, "kind": "ok"},
    }


def _guard_commit(flow: Flow, state: Mapping[str, Any]) -> str:
    """The rule that nothing unreviewed lands, checked on the facts whatever the document says."""
    approved = state.get("approved_tree")
    verdicts = state.get("verdicts") or {}
    for key in sorted(flow.must_accept):
        if _unplanned(flow, key, state):
            continue
        entry = verdicts.get(key)
        if not entry or entry.get("tree") != approved:
            raise RuntimeError(f"commit without {key} accept for approved tree")
        if not _is_accept(entry.get("verdict") or {}):
            raise RuntimeError(f"commit with non-accept {key} verdict")
    if not approved:
        raise RuntimeError("commit without approved tree")
    if state.get("checked_tree") != approved or not (state.get("checks_result") or {}).get("passed"):
        raise RuntimeError("commit without passing checks for approved tree")
    for key, entry in verdicts.items():
        if entry.get("tree") == approved and not _is_accept(entry.get("verdict") or {}):
            raise RuntimeError(f"commit with non-accept {key} verdict")
    if flow.must_approve and not _approved(state, approved):
        raise RuntimeError("commit without the approval the document asks for")
    builders = set(state.get("builders") or [])
    if not any(
        flow.role(key) == "review" and flow.agent(key) not in builders and _accepted(state, key, approved)
        for key in verdicts
    ):
        raise RuntimeError("commit without an independent review of approved tree")
    return str(approved)


def _commit_node(deps: GraphDeps, state: GraphState, flow: Flow | None = None) -> dict[str, Any]:
    flow = flow or classic()
    approved = _guard_commit(flow, state)
    if deps.approval_required() and not _approved(state, approved):
        # The project became manual after the last decision.
        return {"redirect": GATE, "ask": None, "resume_to": None, "last": {"node": "commit", "kind": "unapproved"}}
    lost = _lost_merge(deps, flow, state, "commit")
    if lost is not None:
        return lost
    plan = state.get("plan") or {}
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
        updates: dict[str, Any] = {
            "commit_error": error_text,
            "commit_refusals": refusals,
            "commit_sha": None,
            "feedback": feedback,
            **_back_to_checks(),
        }
        if refusals >= 2:
            payload = _ask_payload(
                "commit_refused",
                f"Commit refused twice in a row: {json.dumps(error_text)}. "
                "Suggested answer: retry (checks and all verdicts run again) or abandon.",
                {"node": "commit", "error": error_text, "refusals": refusals},
            )
            return _ask_update(
                str(flow.checks), payload, **updates, last={"node": "commit", "kind": "refused_limit"},
            )
        return {
            **updates,
            "redirect": flow.checks,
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
        "outcome": "ok",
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


def _sync_node(deps: GraphDeps, state: GraphState, flow: Flow, step: MergeStep | None = None) -> dict[str, Any]:
    ws = _ws(state)
    merge = deps.workspace.merge_integration(ws) if step is None else deps.workspace.merge_branch(ws, step)
    note_updates = _merge_detail_updates(deps, state, merge.detail)
    if merge.status == "conflict":
        conflict_round = int(state.get("conflict_round") or 0) + 1
        conflict_limit = int(state.get("conflict_limit") or deps.limits.conflict_rounds)
        files = list(merge.files)
        if step is not None and merge.unmarked > MERGE_FILES_MAX:
            raise MergeStepError(
                f"This branch conflicts in {merge.unmarked} files without conflict markers (binary, or deleted or "
                "renamed on one side). They are too many to decide one by one here.", step, files,
            )
        if step is not None and merge.unmarked:
            note_updates["plan"] = _with_unmarked(state.get("plan") or {}, merge)
        quoted = _first_names(files, merge.unmarked) or "unknown"
        listed = files[:MERGE_FILES_MAX]
        if state.get("merge_step"):
            note_updates["merge_step"] = {**state["merge_step"], "files": [shown(f) for f in listed]}
        if conflict_round > conflict_limit:
            last = _last_feedback(state)
            last_line = f" Last feedback: {last}" if last else ""
            payload = _ask_payload(
                "conflict_limit",
                f"Merge conflict limit reached ({conflict_limit}); files: {quoted}.{last_line} "
                "Suggested answer: retry to resolve with another set of conflict rounds, or abandon.",
                {
                    "files": listed,
                    "file_count": len(files),
                    "conflict_round": conflict_round,
                    "limit": conflict_limit,
                    "last_feedback": last,
                },
            )
            updates = _ask_update(
                str(flow.fixer),
                payload,
                conflict_round=conflict_round,
                last={"node": "sync", "kind": "conflict_limit"},
            )
            updates.update(note_updates)
            return updates
        feedback = list(state.get("feedback") or [])
        feedback.append(
            "Merge conflict in: " + (_conflicts_text(merge) or "(unknown files)")
            + ". Resolve the conflict in the worktree; do not commit; "
            "checks and all verdicts will run again."
            + (_ATTRIBUTES_CONFLICT if any(name.rsplit("/", 1)[-1] == ".gitattributes" for name in files) else "")
        )
        updates = {
            "conflict_round": conflict_round,
            "feedback": feedback,
            "checks_mode": "review",
            "outcome": "conflict",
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
            "outcome": "changed",
            "ask": None,
            "resume_to": None,
            "last": {"node": "sync", "kind": "merged"},
        }
        updates.update(note_updates)
        return updates
    updates = {
        "outcome": "ok",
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
                "sync", payload, last={"node": "integrate", "kind": "error"}
            )
        return {
            "integrated_sha": result.sha,
            "integrated_base": getattr(result, "base", None),
            "outcome": "integrated",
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
                last={"node": "integrate", "kind": "moved_limit"},
            )
        return {
            "moved_rounds": moved,
            "outcome": "moved",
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
        "integrate", payload, last={"node": "integrate", "kind": "blocked"}
    )


def _ask_node(deps: GraphDeps, state: GraphState, flow: Flow) -> dict[str, Any]:
    request = state.get("ask") or {}
    payload = {
        "kind": request.get("kind", ""),
        "question": request.get("question", ""),
        "context": request.get("context") if isinstance(request.get("context"), dict) else {},
    }
    step = state.get("merge_step")
    if step:
        payload["context"] = {**payload["context"], "merge": step}
    answer = interrupt(payload)
    kind = str(payload.get("kind") or "")
    decision = None
    if isinstance(answer, Mapping):
        text = str(answer.get("text") or "")
        decision = answer.get("decision")
        if (decision in ("fix", "diagnose")) == (kind == "approval"):
            decision = None
    else:
        text = answer if isinstance(answer, str) else str(answer)
    if decision is None and text.strip().lower() == "abandon":
        return {
            "ask": None,
            "resume_to": None,
            "failed_reason": "abandoned by user",
            "last": {"node": "ask", "kind": "abandoned"},
        }
    context = payload["context"]
    resume_to = str(state.get("resume_to") or flow.entry)
    if decision == "diagnose":
        asked_again = {k: v for k, v in (request.get("context") or {}).items() if k != "diagnosis"}
        return {
            "ask": {**request, "context": {**asked_again, "again": True}}, "resume_to": resume_to,
            "last": {"node": "ask", "kind": "diagnose"},
        }
    fixed: dict[str, Any] = {}
    if decision == "fix":
        # Without `skip` the card was up to date. With it, what it names is the project's own business now.
        skip = answer.get("skip") if isinstance(answer, Mapping) else None
        changes = {str(c["kind"]): c for c in context.get("changes") or [] if str(c["kind"]) not in (skip or ())}
        if "close" in changes:
            return _already_done(deps, state, context)
        how = answer.get("how") if isinstance(answer, Mapping) else None
        if how == "split":
            return {
                "ask": None, "resume_to": flow.entry, "last": {"node": "ask", "kind": "fixed"},
                "plan_guidance": [*(state.get("plan_guidance") or []), _TOO_BIG],
                "round_limit": int(state.get("round") or 0) + _rounds(deps, flow),
            }
        fixed, resume_to, text = _fixed(flow, state, kind, changes, context, resume_to, refreshed=skip is not None)
        if how == "stronger":
            fixed = {**fixed, "stronger": True}
        ours = deps.rescue.checks if deps.rescue is not None else None
        if skip is not None and "checks" not in changes and ours is not None and ours != list(state.get("checks") or []):
            fixed = {**fixed, "checks": list(ours), "checks_proposed": True}
        if not text:
            return {**fixed, "ask": None, "resume_to": resume_to, "last": {"node": "ask", "kind": "fixed"}}
    if kind == "approval":
        approve = decision == "approve" if decision else text.strip().lower() == "approve"
        return _decided(deps, flow, state, resume_to, str(context.get("tree") or ""), approve, text)
    if kind in ("checks_blocked", "check_unavailable") and deps.rescue is not None:
        # The project may have been fixed from another ticket: try again with what it says now.
        fresh = {"ask": None, "last": {"node": "ask", "kind": "answered"}}
        if deps.rescue.checks is not None:
            fresh["checks"] = list(deps.rescue.checks)
            if fresh["checks"] != list(state.get("checks") or []):
                fresh["checks_proposed"] = False            # the user wrote others in the project meanwhile
        if text.strip().lower() == "retry":
            return {**fresh, "resume_to": resume_to}
        if resume_to == "precheck":             # "go on anyway": the ticket may be the one that fixes the checks
            return {**fresh, "resume_to": flow.entry, **_told_at_the_start(flow, state, f"User guidance: {text}")}
        if flow.fixer is not None:
            return {
                **fresh, "resume_to": flow.fixer,
                "feedback": [*(state.get("feedback") or []), f"User guidance: {text}"],
                "round_limit": max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1),
            }
    updates: dict[str, Any] = {
        "ask": None,
        "resume_to": resume_to,
        "worktree_repair": False,
        "last": {"node": "ask", "kind": "answered"},
        **fixed,
    }
    if kind == "round_limit":
        updates["round_limit"] = int(state.get("round") or 0) + _rounds(deps, flow)
    elif kind == "conflict_limit":
        updates["conflict_limit"] = int(state.get("conflict_round") or 0) + int(deps.limits.conflict_rounds)
    elif kind == "moved_limit":
        updates["moved_rounds"] = 0
    elif kind == "no_changes":
        updates["round_limit"] = max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1)
    elif kind == "diff_too_large":
        updates["large_diff_consent_tree"] = str(context.get("tree") or state.get("tree") or "")
        updates["resume_to"] = resume_to = str(flow.checks)
    elif kind == "tree_changed":
        if resume_to == flow.checks:
            updates.update(_back_to_checks())
    elif kind == "commit_refused":
        updates["commit_refusals"] = 0
    asked = flow.nodes.get(resume_to)
    if asked is not None and asked.type == "question":
        updates["answers"] = {**(state.get("answers") or {}), resume_to: {"question": asked.text, "text": text}}
    elif flow.roles.get(resume_to) == "lead":
        updates["plan_guidance"] = [*(state.get("plan_guidance") or []), text]
    elif resume_to in flow.writers:
        feedback = list(state.get("feedback") or [])
        if kind == "no_changes":
            # The next round has to know that the last one left no file, whatever it reported.
            explained, _ = _builder_explanation(context.get("report"))
            feedback.append("The previous build round finished without changing any file. " + explained)
        feedback.append(f"User guidance: {text}")
        updates["feedback"] = feedback
    else:
        # The answer to a group goes to the members it was about.
        keys = [str(r) for r in context.get("roles") or []] if resume_to in flow.groups else [resume_to]
        notes = {k: list(v) for k, v in (state.get("notes") or {}).items()}
        invalid = dict(state.get("invalid") or {})
        for key in keys:
            notes.setdefault(key, []).append(text)
            if key in invalid:
                invalid[key] = 0
        updates["notes"] = notes
        updates["invalid"] = invalid
    return updates


_TOO_BIG = (
    "The agent that writes the code stopped several times on this ticket and left no file changed. It is too much for "
    "one agent: split it into smaller tickets."
)


def _told_at_the_start(flow: Flow, state: Mapping[str, Any], text: str) -> dict[str, Any]:
    """Where an instruction goes when no agent has worked yet, so that the ones to come read it."""
    if flow.roles.get(flow.entry) == "lead":
        return {"plan_guidance": [*(state.get("plan_guidance") or []), text]}
    if flow.kind == "merge":                    # each branch starts without feedback; the ticket's text stays
        return {"details": f"{state.get('details') or ''}\n\n{text}".strip()}
    return {"feedback": [*(state.get("feedback") or []), text]}


def _fixed(
    flow: Flow, state: Mapping[str, Any], kind: str, changes: Mapping[str, Mapping[str, Any]],
    context: Mapping[str, Any], resume_to: str, *, refreshed: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """What the fix changes in the ticket, where it goes on, and what to tell the agent there (none: "").
    The time limit and the folders are the project's: this worker started with the new ones. The permission to
    download is the project's too (rescue.allow)."""
    updates: dict[str, Any] = {}
    if "checks" in changes:
        updates["checks"] = [str(c) for c in changes["checks"]["to"]]
        updates["checks_proposed"] = True
    guidance = str((changes.get("guidance") or {}).get("to") or "")
    settings = refreshed or any(k in changes for k in ("prepare", "checks", "timeout", "path"))
    if kind in ("checks_blocked", "check_unavailable") and not guidance:
        return updates, resume_to, ""
    if guidance and resume_to == "precheck":
        return {**updates, **_told_at_the_start(flow, state, f"Guidance: {guidance}")}, resume_to if settings else flow.entry, ""
    if guidance and resume_to == flow.checks and flow.fixer is not None:       # the checks read nothing: the fixer does
        updates["feedback"] = [*(state.get("feedback") or []), f"Guidance: {guidance}"]
        updates["round_limit"] = max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1)
        return updates, str(flow.fixer), ""
    if kind == "round_limit" and settings and not guidance and flow.checks is not None:
        updates.update(_back_to_checks())
        resume_to = flow.checks
    if kind == "no_changes":
        updates["round_limit"] = max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1)
    return updates, resume_to, guidance or "retry"


def _already_done(deps: GraphDeps, state: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
    """The user agreed that the project already has what the ticket asks: it ends with a report and no commit."""
    tree = deps.workspace.snapshot(_ws(state))
    why = str((context.get("diagnosis") or {}).get("why") or "The project already does what the ticket asks.")
    report = {"summary": why, "files_changed": [], "checks_run": [], "risks": [], "follow_ups": []}
    return {
        "ask": None, "resume_to": "finish", "reported_tree": tree,
        "reports": {"diagnosis": {"tree": tree, "report": report}},
        "last": {"node": "ask", "kind": "already_done"},
    }


def _decided(
    deps: GraphDeps, flow: Flow, state: Mapping[str, Any], node: str, tree: str, approve: bool, text: str,
) -> dict[str, Any]:
    if approve:
        return {
            "approval": {"tree": tree}, "ask": None, "resume_to": node,
            "last": {"node": "ask", "kind": "approved"},
        }
    updates: dict[str, Any] = {
        **_back_to_checks(),
        "approval": None,
        "feedback": [*(state.get("feedback") or []), f"The user rejected the result: {text}"],
        "rejections": int(state.get("rejections") or 0) + 1,
        # The user's own request never dies at the round limit.
        "round_limit": max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1),
        "ask": None,
        "last": {"node": "ask", "kind": "rejected"},
    }
    target = flow.edges.get((node, "rejected"), str(flow.fixer))
    return {**updates, "resume_to": _resolve(deps, flow, target, {**state, **updates})}


def _finish_node(deps: GraphDeps, state: GraphState) -> dict[str, Any]:
    sha = state.get("integrated_sha")
    reason = state.get("failed_reason")
    split_children = state.get("split_children")
    split_requested = state.get("split_requested")
    split_output = state.get("split_output")
    split_reason = (
        split_output.get("reason") if isinstance(split_output, Mapping) else None
    )
    if not split_reason and split_requested:
        requested = split_requested
        split_reason = (
            requested.get("reason") if isinstance(requested, Mapping) else requested
        )
    elif not split_reason and split_children:
        split_reason = state.get("split_reason")
    follow_ups = [dict(r) for r in (state.get("follow_ups") or [])]
    unqueued = [f"{r.get('title', '')}: {r.get('details', '')}" for r in follow_ups if not r.get("queued")]
    checks_result = state.get("checks_result") or {}
    no_checks = not list(state.get("checks") or [])
    status = (
        "split" if split_children
        else "split_requested" if split_requested
        else "integrated" if sha else "reported" if state.get("reported_tree") else "failed"
    )
    result = {
        "status": status,
        "reason": (
            str(split_reason or "") if (split_children or split_requested)
            else reason if reason else None
        ),
        "no_checks": bool(no_checks),
        "checks_note": "no checks configured" if no_checks else "",
        "checks": checks_result,
        "follow_ups": follow_ups,
        "follow_ups_text": "\n".join(unqueued),
        "notes": [str(n) for n in (state.get("result_notes") or [])],
        "runs": [dict(r) for r in (state.get("runs") or [])],
    }
    if sha:
        result["sha"] = sha
        result["diff"] = {"base": state["integrated_base"], "head": sha} if state.get("integrated_base") else None
    if state.get("reported_tree"):
        result["reports"] = {k: dict(v)["report"] for k, v in (state.get("reports") or {}).items()}
    if split_children:
        result["children"] = [dict(c) for c in split_children]
    return {"finished": True, "result": result, "last": {"node": "finish", "kind": "done"}}


# --- graph ------------------------------------------------------------------

def _with_changes(flow: Flow, state: Mapping[str, Any], pending: Sequence[Any], effect: str) -> dict[str, Any]:
    """The user's new wishes become part of the ticket, and everything said before them is void."""
    known = [dict(c) for c in state.get("changes") or []]
    return {
        **_back_to_checks(),
        "approval": None,
        "commit_error": None,
        "changes": known + [{"id": int(c.id), "text": str(c.text), "effect": effect} for c in pending],
        # A role that was interrupted must not go on in a session that never saw the change.
        "attempts": _bumped_attempts(state, *(flow.agent_keys * len(pending))),
    }


def _pending_changes(deps: GraphDeps, state: Mapping[str, Any]) -> list[Any]:
    known = {c["id"] for c in state.get("changes") or []}
    return [c for c in deps.changes.pending(str(state["ticket_id"])) if int(c.id) not in known]


def _changed(
    deps: GraphDeps, flow: Flow, name: str, state: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Take in the changes the user asked for since the last node. Returns the updates, and whether the
    node still runs."""
    pending = _pending_changes(deps, state)
    if not pending:
        return {}, True
    landing = name in ("commit", "sync", "integrate") or (
        name == flow.checks and state.get("checks_mode") == "merge"
    )
    if landing or flow.kind == "merge":
        # Too late for this ticket: what is reviewed goes in, the wish becomes the next one.
        for change in pending:
            deps.changes.move(str(state["ticket_id"]), change)
        return {}, True
    if name in ("prepare", flow.entry):
        return _with_changes(flow, state, pending, "added"), True
    if not state.get("round") or flow.fixer is None:
        return {**_with_changes(flow, state, pending, "added"), "redirect": flow.entry}, False
    text = "\n".join("- " + _indent_continuations(c.text, "  ") for c in pending)
    return {
        **_with_changes(flow, state, pending, "reopened"),
        "redirect": flow.fixer,
        "feedback": [*(state.get("feedback") or []), f"The user changed the ticket:\n{text}"],
        "round_limit": max(int(state.get("round_limit") or 0), int(state.get("round") or 0) + 1),
    }, False


def build_graph(deps: GraphDeps, checkpointer: Any, pipeline: Compiled | None = None):
    _disable_tracing()
    flow = classic() if pipeline is None else Flow(pipeline)

    def node(name: str, fn: Callable[[GraphState], dict[str, Any]], *, stage: str | None = None, record: bool = False):
        def attempt(state: GraphState) -> dict[str, Any]:
            try:
                return fn(state)
            except WorktreeRepairable as exc:
                if flow.fixer is None:
                    return _workspace_error_updates(name, state, exc, deps.redact)
                return _worktree_repair_updates(state, exc, deps.redact)
            except MergeStepError as exc:
                return _merge_stuck_updates(name, exc, deps.redact)
            except WorkspaceError as exc:
                return _workspace_error_updates(name, state, exc, deps.redact)

        def wrapped(state: GraphState) -> dict[str, Any]:
            step = int(state.get("steps") or 0) + 1
            fresh: dict[str, Any] = {"steps": step, "outcome": None, "redirect": None}
            changed, runs = ({}, True) if stage is None else _changed(deps, flow, name, state)
            if not runs:
                return {
                    **fresh, **changed, "ask": None, "resume_to": None,
                    "last": {"node": name, "kind": "ticket_changed"},
                }
            current = {**state, **changed}
            key = f"{state['ticket_id']}-g{state['generation']}-{name}-{step}"
            if stage is not None:
                deps.recorder.event(
                    "stage", {"node": stage, "round": int(state.get("round") or 0)},
                    ticket_id=str(state["ticket_id"]),
                )
            if record:
                deps.recorder.run_started(
                    key=key, ticket_id=str(state["ticket_id"]), generation=int(state["generation"]),
                    node=name, agent=None, role=None, round=int(state.get("round") or 0), tree=state.get("tree"),
                )
            updates = attempt(current)
            if record:
                ask = updates.get("ask")
                deps.recorder.run_finished(
                    key, state="failed" if ask else "ok", error=str(ask.get("question")) if ask else None,
                    output=_engine_output(flow, name, updates),
                )
            _after_side_effects(name)
            return {**fresh, **changed, **updates}
        wrapped.__name__ = f"node_{name}"
        return wrapped

    builder = StateGraph(GraphState)
    names: list[str] = []

    def add(name: str, fn: Callable[[GraphState], dict[str, Any]], **options: Any) -> None:
        names.append(name)
        builder.add_node(name, node(name, fn, **options))

    def agent(name: str) -> Callable[[GraphState], dict[str, Any]]:
        if flow.roles[name] == "lead":
            return lambda s: _plan_node(deps, flow, s)
        if flow.output(name) is Output.SPLIT:
            return lambda s: _splitter_node(deps, flow, s, name)
        if name in flow.writers:
            return lambda s: _build_node(deps, s, name, flow)
        if flow.output(name) is Output.VERDICT:
            return lambda s: _verdict_node(deps, flow, s, name)
        run = _report_node if name in flow.pre_reports else _release_node
        return lambda s: run(deps, flow, s, name)

    def drawn(fn: Callable[..., dict[str, Any]], name: str) -> Callable[[GraphState], dict[str, Any]]:
        return lambda s: fn(deps, flow, s, name)

    add("prepare", lambda s: _prepare(deps, s, flow), stage="prepare")
    if flow.kind not in ("subdivide", "plan"):
        add("precheck", lambda s: _precheck_node(deps, s, flow))
    add("diagnose", lambda s: _diagnose_node(deps, s, flow))
    for name, item in flow.nodes.items():
        if item.type == "integrate" or (item.type == "agent" and item.group):
            continue
        if item.type == "agent":
            add(name, agent(name), stage=name)
        elif item.type == "checks":
            add(name, lambda s: _checks_node(deps, s, flow), stage=name, record=True)
        elif item.type == "split":
            add(name, lambda s: _split_node(deps, flow, s), stage=name)
        else:
            fn = {
                "group": _group_node, "condition": _condition_node, "question": _question_node,
                "approval": _approval_node, "merge": _merge_node, "report": _report_end_node,
            }[item.type]
            add(name, drawn(fn, name), stage=name, record=item.type == "merge")
    if flow.kind in ("work", "merge"):
        add(GATE, drawn(_approval_node, GATE), stage=GATE)
        # The drawing shows these three as one piece.
        add("commit", lambda s: _commit_node(deps, s, flow), stage="integrate")
        add("sync", lambda s: _landing_sync(deps, s, flow), stage="integrate")
        add("integrate", lambda s: _integrate_node(deps, s), stage="integrate", record=True)
    add("ask", lambda s: _ask_node(deps, s, flow))
    add("finish", lambda s: _finish_node(deps, s))

    targets = {name: name for name in names}
    builder.add_edge(START, "prepare")
    for name in names:
        if name == "finish":
            continue
        path = _route_after_ask if name == "ask" else (lambda s, n=name: _route(deps, flow, n, s))
        builder.add_conditional_edges(name, path, targets)
    builder.add_edge("finish", END)
    return builder.compile(checkpointer=checkpointer)


def _engine_output(flow: Flow, name: str, updates: Mapping[str, Any]) -> dict[str, Any] | None:
    if name == flow.checks:
        result = updates.get("checks_result")
        return dict(result) if isinstance(result, dict) else None
    return dict(updates.get("last") or {}) or None
