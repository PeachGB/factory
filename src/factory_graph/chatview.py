"""What the chat's model reads of the app: a short summary and the on-demand app_read.

Everything here is read-only and project-scoped. Secrets, provider addresses, the text of outside
requests, other projects and paths of this machine never leave these functions.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .api import h_tickets
from .contracts import WorkspaceError
from .docstore import Invalid, NotFound, instructions
from .external import ExternalStore
from .keys import KeyRing
from .mergeflow import ACTIVE, MergeDesk

PROJECT_FIELDS = (
    "name", "mode", "target_branch", "integration_branch", "checks", "network",
    "try_command", "try_network", "extra_ro_paths", "pipeline", "research_pipeline",
    "devops_pipeline",
)
APP_READ_WHAT = ("branches", "pipeline", "agent", "skill", "ticket", "diff")
_BRANCH_FIELDS = (
    "name", "sha", "date", "subject", "ahead", "behind", "dirty",
    "source_reason", "target_reason",
)
_MERGE_FIELDS = (
    "ticket_id", "state", "target_branch", "target_sha", "integration_sha", "merge_sha",
)
_SOURCE_FIELDS = ("name", "sha", "state", "now", "inside")


class ReadError(Exception):
    """A clear error for the model, with no host detail."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1)


def _blocked_reason(value: Any) -> str | None:
    if isinstance(value, Mapping):
        reason = value.get("reason")
        if isinstance(reason, str) and reason:
            return reason
    return None


def project_info(project: Any) -> dict[str, Any]:
    """The project's settings, without the repository path."""
    info: dict[str, Any] = {"project_id": project.id}
    for name in PROJECT_FIELDS:
        info[name] = getattr(project, name)
    return info


def _pause(context: Any, project: Any) -> dict[str, Any]:
    state = context.queue.project_state(str(project.id))
    return {"paused": bool(state.paused), "pause_reason": state.pause_reason}


def _merge_status(context: Any, project: Any) -> dict[str, Any] | None:
    try:
        integration = context.branches.integration
        integration.git(project).tips()      # MergeDesk.status reports a missing repo as an empty merge
        status = MergeDesk(context.queue, integration).status(project)
    except WorkspaceError:
        return None
    current = status.get("current")
    clean_current = None
    if isinstance(current, Mapping):
        clean_current = {k: current.get(k) for k in _MERGE_FIELDS if k in current}
        blocked = _blocked_reason(current.get("blocked"))
        if blocked is not None:
            clean_current["blocked"] = {"reason": blocked}
    tickets = []
    for item in status.get("tickets") or ():
        if isinstance(item, Mapping):
            tickets.append({"id": item.get("id"), "title": item.get("title")})
    return {
        "ahead": int(status.get("ahead") or 0),
        "behind": int(status.get("behind") or 0),
        "tickets": tickets,
        "current": clean_current,
    }


def _branch_merges(context: Any, project: Any) -> list[dict[str, Any]] | None:
    try:
        stored = context.queue.branch_merges(project.id)
        if any(row.state in ACTIVE for row in stored):
            context.branches.integration.git(project).tips()   # active() hides a missing repo as []
        rows = context.branches.active(project)
    except WorkspaceError:
        return None
    result = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        item = {
            "ticket_id": row.get("ticket_id"),
            "state": row.get("state"),
            "ticket_state": row.get("ticket_state"),
            "target_branch": row.get("target_branch"),
            "target_sha": row.get("target_sha"),
            "merge_sha": row.get("merge_sha"),
            "sources": [
                {key: source.get(key) for key in _SOURCE_FIELDS if key in source}
                for source in row.get("sources") or ()
                if isinstance(source, Mapping)
            ],
            "checked": bool(row.get("checked")),
        }
        blocked = _blocked_reason(row.get("blocked"))
        if blocked is not None:
            item["blocked"] = {"reason": blocked}
        result.append(item)
    return result


def _outside_requests(context: Any, project: Any) -> int:
    return len(ExternalStore(context.queue).list(
        str(project.id), states=("pending",), limit=100,
    ))


def _agents(docs: Any) -> list[dict[str, Any]]:
    effective = docs.effective_agents()
    result = []
    for agent_id in sorted(effective):
        doc = effective[agent_id]
        result.append({
            "id": agent_id,
            "name": doc.name,
            "role": doc.role,
            "models": list(doc.models),
            "effort": doc.effort,
            "access": doc.access,
            "skills": list(doc.skills),
        })
    return result


def _step_name(node: Any, agents: Mapping[str, Any]) -> str:
    if node.type == "agent":
        agent = agents.get(node.agent)
        return agent.name if agent is not None else node.agent
    if node.type == "group":
        return node.label
    return node.id


def _pipelines(docs: Any) -> list[dict[str, Any]]:
    rows = docs.list_pipelines()
    agents = docs.effective_agents()
    result = []
    for row in rows:
        try:
            doc = docs.get_pipeline(row.id)[0]
        except Invalid:      # one broken file must not stop every answer
            steps = None
        else:
            steps = [_step_name(node, agents) for node in doc.nodes]
        result.append({"id": row.id, "name": row.name, "kind": row.kind, "steps": steps})
    return result


def _providers(context: Any) -> list[dict[str, Any]]:
    keys = KeyRing.default_stores(context.docs.config_dir)
    result = []
    for name, provider in context.config.providers.items():
        env = provider.api_key_env
        if not env:
            state = "not_needed"
        else:
            state = "present" if keys.present(env) else "missing"
        result.append({"name": name, "key": state})
    return result


def _limits(config: Any) -> dict[str, Any]:
    return {
        "max_parallel": config.service.max_parallel,
        "build_rounds": config.limits.build_rounds,
        "conflict_rounds": config.limits.conflict_rounds,
        "event_days": config.service.event_days,
    }


def summary(context: Any, project: Any) -> dict[str, Any]:
    """The short state sent in every chat message."""
    return {
        "project": project_info(project),
        **_pause(context, project),
        "merge": _merge_status(context, project),
        "branch_merges": _branch_merges(context, project),
        "outside_requests": _outside_requests(context, project),
        "agents": _agents(context.docs),
        "pipelines": _pipelines(context.docs),
        "providers": _providers(context),
        "limits": _limits(context.config),
    }


# --- app_read -----------------------------------------------------------------------

def _ticket(context: Any, ticket_id: str) -> Any:
    ticket = context.queue.get(ticket_id)
    if ticket is None or ticket.project_id != context.project_id:
        raise ReadError(f"not found: ticket {ticket_id}")
    return ticket


def _read_branches(context: Any, target: str | None) -> dict[str, Any]:
    try:
        project = context.projects.get(str(context.project_id)).doc
        listed = context.branches.branches(project, target)
    except (NotFound, Invalid) as exc:
        raise ReadError(str(exc)) from None
    return {
        "target": listed.get("target"),
        "branches": [
            {key: row.get(key) for key in _BRANCH_FIELDS if key in row}
            for row in listed.get("branches") or ()
            if isinstance(row, Mapping)
        ],
        "truncated": bool(listed.get("truncated")),
    }


def _read_pipeline(context: Any, pipeline_id: str) -> dict[str, Any]:
    try:
        doc, _hash, _builtin, _issues = context.docs.get_pipeline(pipeline_id)
    except NotFound as exc:
        raise ReadError(str(exc)) from None
    except Invalid as exc:
        raise ReadError(f"invalid pipeline {pipeline_id}: {exc}") from None
    return doc.model_dump(mode="json", by_alias=True)


def _read_agent(context: Any, agent_id: str) -> dict[str, Any]:
    try:
        doc, _hash, _builtin, _issues = context.docs.get_agent(agent_id)
        text = instructions(doc, context.docs.skills.texts())
    except NotFound as exc:
        raise ReadError(str(exc)) from None
    except Invalid as exc:
        raise ReadError(f"invalid agent {agent_id}: {exc}") from None
    return {**doc.model_dump(mode="json", by_alias=True), "instructions": text}


def _read_skill(context: Any, skill_id: str) -> dict[str, Any]:
    try:
        skill = context.docs.get_skill(skill_id)
    except NotFound as exc:
        raise ReadError(str(exc)) from None
    except Invalid as exc:
        raise ReadError(f"invalid skill {skill_id}: {exc}") from None
    return skill.model_dump(mode="json", by_alias=True)


def _read_ticket(context: Any, ticket_id: str) -> dict[str, Any]:
    ticket = _ticket(context, ticket_id)
    queue = context.queue
    found = h_tickets.runs(queue, ticket_id=ticket.id)
    plan = next(
        (run["output"] for run in reversed(found) if run.get("role") == "lead" and run.get("output")),
        None,
    )
    latest: dict[str, Mapping[str, Any]] = {}
    for run in found:
        latest[str(run.get("node"))] = run
    stages = []
    for node, run in latest.items():
        stage = {
            "node": node,
            "role": run.get("role"),
            "agent": run.get("agent"),
            "state": run.get("state"),
            "output": run.get("output"),
        }
        if run.get("error"):
            stage["error"] = run["error"]
        stages.append(stage)
    question = None
    if ticket.state == "needs_you" and isinstance(ticket.question, Mapping):
        raw = ticket.question
        question = {
            "interrupt_id": raw.get("interrupt_id"),
            "kind": raw.get("kind") or "question",
            "question": str(raw.get("question") or ""),
        }
    return {
        "id": ticket.id,
        "title": ticket.title,
        "state": ticket.state,
        "stage": ticket.stage,
        "priority": ticket.priority,
        "template": ticket.template,
        "details": ticket.details,
        "assumptions": ticket.assumptions,
        "checks": ticket.checks,
        "plan": plan,
        "stages": stages,
        "question": question,
        "changes": [
            {
                "id": change.id,
                "text": change.text,
                "state": change.state,
                "effect": change.effect,
                "new_ticket_id": change.new_ticket_id,
                "created_at": change.created_at,
                "applied_at": change.applied_at,
            }
            for change in queue.changes(ticket.id)
        ],
    }


def _read_diff(context: Any, ticket_id: str) -> dict[str, Any]:
    ticket = _ticket(context, ticket_id)
    try:
        branch = h_tickets.diff_branch(context.queue, context.projects, ticket)
        found = context.branches.integration.ticket_diff(
            ticket, branch, path=None, max_chars=h_tickets.MAX_LIVE_DIFF,
        )
    except (NotFound, Invalid) as exc:
        raise ReadError(str(exc)) from None
    if found is None:
        raise ReadError(f"not found: ticket {ticket.id} has no changes to show")
    diff, live = found
    return {
        "files": list(diff.files),
        "text": diff.text,
        "total": len(diff.text),
        "truncated": diff.truncated,
        "live": live,
    }


def _require_id(what: str, value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ReadError(f"id is required for {what}")
    return value


def app_read(context: Any, arguments: Mapping[str, Any]) -> str:
    """One read of the app for the chat's model; returns JSON text for the tool box to page."""
    if not isinstance(arguments, Mapping):
        raise ReadError("arguments must be a JSON object")
    what = arguments.get("what")
    if what not in APP_READ_WHAT:
        raise ReadError(f"unknown what: {what}")
    raw_id = arguments.get("id")
    if raw_id is not None and (not isinstance(raw_id, str) or not raw_id):
        raise ReadError("id must be a non-empty string")
    try:
        if what == "branches":
            value = _read_branches(context, raw_id)
        elif what == "pipeline":
            value = _read_pipeline(context, _require_id(what, raw_id))
        elif what == "agent":
            value = _read_agent(context, _require_id(what, raw_id))
        elif what == "skill":
            value = _read_skill(context, _require_id(what, raw_id))
        elif what == "ticket":
            value = _read_ticket(context, _require_id(what, raw_id))
        else:
            value = _read_diff(context, _require_id(what, raw_id))
    except ReadError:
        raise
    except Exception:
        raise ReadError(f"could not read {what} now") from None
    return _json(value)
