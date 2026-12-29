"""Handlers of sections 3.6 and 3.7."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .. import rescue, templates
from ..queue import Ticket, TicketQueue
from . import schema as s
from .server import RequestContext, RpcError, handler

RUN_SQL = "SELECT * FROM runs WHERE {} ORDER BY id"
# Kept inside `fields` so an edit of the form does not lose them; the API never shows it as a field.
ANSWERS = "answers"
MAX_LIVE_DIFF = 4_000_000


# --- views ---------------------------------------------------------------------

def _question_kind(ticket: Ticket) -> str | None:
    return str(ticket.question.get("kind")) if ticket.state == "needs_you" and ticket.question else None


def row(ticket: Ticket) -> dict[str, Any]:
    return {
        "id": ticket.id, "project_id": ticket.project_id, "title": ticket.title, "kind": ticket.kind,
        "template": ticket.template, "priority": ticket.priority, "state": ticket.state, "start": ticket.start,
        "stage": ticket.stage, "question_kind": _question_kind(ticket), "created_at": ticket.created_at,
        "updated_at": ticket.updated_at, "parent_id": ticket.parent_id, "not_before": ticket.not_before,
        "error": ticket.error,
    }


def runs(queue: TicketQueue, *, ticket_id: str | None = None, run_id: int | None = None) -> list[dict[str, Any]]:
    column, value = ("id", run_id) if ticket_id is None else ("ticket_id", ticket_id)
    with queue.transaction(immediate=False) as conn:
        found = conn.execute(RUN_SQL.format(f"{column} = ?"), (value,)).fetchall()
        usage: dict[int, list[dict[str, Any]]] = {}
        for u in conn.execute(
            f"SELECT u.* FROM run_usage u JOIN runs r ON r.id = u.run_id WHERE r.{column} = ? ORDER BY u.rowid", (value,),
        ):
            usage.setdefault(u["run_id"], []).append({k: u[k] for k in u.keys() if k != "run_id"})
    return [{
        **{k: r[k] for k in (
            "id", "generation", "node", "agent", "role", "round", "tree", "state", "resumes", "started_at",
            "ended_at", "model", "error",
        )},
        "handovers": json.loads(r["handovers_json"]),
        "output": None if r["output_json"] is None else json.loads(r["output_json"]),
        "usage": usage.get(r["id"], []),
    } for r in found]


def _pipeline(queue: TicketQueue, digest: str | None) -> dict[str, Any] | None:
    body = queue.get_document(digest) if digest else None
    if body is None:
        return None
    return {"hash": digest, "id": body["pipeline"]["id"], "name": body["pipeline"]["name"]}


def view(queue: TicketQueue, ticket: Ticket, ticket_runs: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    if ticket_runs is None:
        ticket_runs = runs(queue, ticket_id=ticket.id)
    plans = [r["output"] for r in ticket_runs if r["role"] == "lead" and r["output"]]
    question = ticket.question if ticket.state == "needs_you" else None
    return {
        **row(ticket),
        "details": ticket.details,
        "fields": {k: v for k, v in ticket.fields.items() if k != ANSWERS},
        "assumptions": ticket.assumptions,
        "plan_assumptions": list(plans[-1].get("assumptions") or []) if plans else [],
        "checks": ticket.checks,
        "question": None if question is None else {
            "interrupt_id": question.get("interrupt_id"), "kind": question.get("kind") or "question",
            "question": str(question.get("question") or ""), "context": question.get("context") or {},
        },
        "result": ticket.result,
        "pipeline": _pipeline(queue, ticket.pipeline_hash),
        "changes": [{
            "id": c.id, "text": c.text, "state": c.state, "effect": c.effect, "new_ticket_id": c.new_ticket_id,
            "created_at": c.created_at, "applied_at": c.applied_at,
        } for c in queue.changes(ticket.id)],
        "generation": ticket.generation,
        "attempts": ticket.attempts,
    }


# --- helpers ---------------------------------------------------------------------

def _ticket(ctx: RequestContext, ticket_id: str, *allowed: str) -> Ticket:
    ticket = ctx.context.queue.get(ticket_id)
    if ticket is None:
        raise RpcError("NOT_FOUND", f"ticket not found: {ticket_id}", what="ticket", id=ticket_id)
    if allowed and ticket.state not in allowed:
        raise RpcError(
            "BAD_STATE", f"ticket {ticket_id} is {ticket.state}", state=ticket.state, allowed=list(allowed),
        )
    return ticket


def _check(issues: Sequence[s.Issue]) -> None:
    if issues:
        raise RpcError(
            "INVALID_PARAMS", "invalid params", issues=[i.model_dump(mode="json", exclude_none=True) for i in issues],
        )


def _changed(ctx: RequestContext, ticket: Ticket) -> dict[str, Any]:
    ctx.context.scheduler.kick()
    return row(ticket)


# --- reading -----------------------------------------------------------------------

@handler("ticket.list")
def ticket_list(ctx: RequestContext, params: s.TicketListParams) -> Any:
    queue = ctx.context.queue
    cursor = queue.last_seq()        # before reading: what happens in between is seen twice, never missed
    found = queue.list(
        project_id=params.project_id, states=params.states, limit=params.limit, before=params.before,
    )
    return {"tickets": [row(t) for t in found], "cursor": cursor}


@handler("ticket.get")
def ticket_get(ctx: RequestContext, params: s.TicketGetParams) -> Any:
    queue = ctx.context.queue
    cursor = queue.last_seq()
    ticket = _ticket(ctx, params.id)
    ticket_runs = runs(queue, ticket_id=ticket.id)
    return {"ticket": view(queue, ticket, ticket_runs), "runs": ticket_runs, "cursor": cursor}


@handler("run.get")
def run_get(ctx: RequestContext, params: s.RunGetParams) -> Any:
    found = runs(ctx.context.queue, run_id=params.id)
    if not found:
        raise RpcError("NOT_FOUND", f"run not found: {params.id}", what="run", id=str(params.id))
    return found[0]


def diff_branch(queue: TicketQueue, projects: Any, ticket: Ticket) -> str:
    """The branch a ticket's diff is shown against: its merge destination or the integration branch."""
    merge = queue.get_merge(ticket.id)
    branch_merge = queue.get_branch_merge(ticket.id)
    if merge is not None:
        return merge.target_branch
    if branch_merge is not None:
        return branch_merge.target_branch
    return projects.get(str(ticket.project_id)).doc.integration_branch


@handler("ticket.diff")
def ticket_diff(ctx: RequestContext, params: s.TicketDiffParams) -> Any:
    ticket = _ticket(ctx, params.id)
    branch = diff_branch(ctx.context.queue, ctx.context.projects, ticket)
    diff = ctx.context.integration.ticket_diff(ticket, branch, path=params.path, max_chars=MAX_LIVE_DIFF)
    if diff is None:
        raise RpcError("NOT_FOUND", f"ticket {ticket.id} has no changes to show", what="diff", id=ticket.id)
    found, live = diff
    end = params.offset + params.limit
    return {
        "files": list(found.files), "text": found.text[params.offset:end], "total": len(found.text),
        "truncated": found.truncated or end < len(found.text), "live": live,
    }


# --- writing -----------------------------------------------------------------------

def create(
    ctx: RequestContext, params: s.TicketCreateParams,
    also: Callable[[Any, Any], None] | None = None,
) -> Any:
    answers = [a.model_dump() for a in params.answers]
    _check(templates.validate(
        params.template, params.title, params.fields, assumptions=params.assumptions, answers=answers,
    ))
    project = ctx.context.projects.get(params.project_id).doc
    given = [a for a in answers if a["answer"].strip()]
    ticket = ctx.context.queue.add(
        params.title.strip(),
        details=templates.render(params.template, params.fields, answers),
        repo=project.repo,
        priority=params.priority,
        project_id=project.id,
        kind=templates.kind_of(params.template),
        template=params.template,
        fields={**params.fields, **({ANSWERS: given} if given else {})},
        assumptions=[a.strip() for a in params.assumptions if a.strip()],
        start="now" if params.start else "auto",
        client_key=params.client_key,
        also=also,
    )
    ctx.context.scheduler.kick()
    return view(ctx.context.queue, ticket)


@handler("ticket.create")
def ticket_create(ctx: RequestContext, params: s.TicketCreateParams) -> Any:
    return create(ctx, params)


@handler("ticket.update")
def ticket_update(ctx: RequestContext, params: s.TicketUpdateParams) -> Any:
    ticket = _ticket(ctx, params.id, "queued")
    if ticket.attempts:
        raise RpcError("BAD_STATE", f"ticket {ticket.id} already started", state="started", allowed=["queued"])
    _check(templates.validate(ticket.template, params.title, params.fields, assumptions=params.assumptions))
    answers = ticket.fields.get(ANSWERS) or []
    updated = ctx.context.queue.update(
        ticket.id,
        title=params.title.strip(),
        details=templates.render(ticket.template, params.fields, answers),
        fields={**params.fields, **({ANSWERS: answers} if answers else {})},
        assumptions=[a.strip() for a in params.assumptions if a.strip()],
    )
    return view(ctx.context.queue, updated)


@handler("ticket.start")
def ticket_start(ctx: RequestContext, params: s.TicketStartParams) -> Any:
    _ticket(ctx, params.id, "queued")
    return _changed(ctx, ctx.context.queue.start(params.id))


@handler("ticket.interrupt")
def ticket_interrupt(ctx: RequestContext, params: s.TicketInterruptParams) -> Any:
    _ticket(ctx, params.id, "running", "queued")
    ticket = ctx.context.queue.interrupt(params.id)       # first the hold: the worker that dies reads it
    ctx.context.scheduler.interrupt(params.id)
    return _changed(ctx, ticket)


@handler("ticket.cancel")
def ticket_cancel(ctx: RequestContext, params: s.TicketCancelParams) -> Any:
    _ticket(ctx, params.id, "queued", "running", "needs_you", "failed")
    ticket = ctx.context.queue.cancel(params.id)
    ctx.context.scheduler.interrupt(params.id)
    return _changed(ctx, ticket)


@handler("ticket.retry")
def ticket_retry(ctx: RequestContext, params: s.TicketRetryParams) -> Any:
    ticket = _ticket(ctx, params.id, "failed", "cancelled")
    if ticket.kind == "merge":
        merge = ctx.context.queue.get_merge(ticket.id)
        branch_merge = ctx.context.queue.get_branch_merge(ticket.id)
        state = merge.state if merge is not None else (
            branch_merge.state if branch_merge is not None else "missing"
        )
        if state != "preparing":
            raise RpcError("BAD_STATE", "the merge is not preparing any more", state=state, allowed=["preparing"])
    return _changed(ctx, ctx.context.queue.retry(params.id))


@handler("ticket.priority")
def ticket_priority(ctx: RequestContext, params: s.TicketPriorityParams) -> Any:
    _ticket(ctx, params.id, "queued")
    return _changed(ctx, ctx.context.queue.set_priority(params.id, params.priority))


def _predict(ctx: RequestContext, ticket: Ticket) -> str:
    """What the engine will do with a change (section 8). It decides again when it reads it."""
    if ticket.state == "done" or ticket.kind == "merge" or (ticket.state == "running" and ticket.stage == "integrate"):
        return "new_ticket"
    stages = ctx.context.queue.read_events(ticket_id=ticket.id, kinds=["stage"], limit=1, latest=True)
    return "reopened" if stages and stages[-1].data.get("round") else "added"


def change(
    ctx: RequestContext, params: s.TicketChangeParams,
    also: Callable[[Any, Any], None] | None = None,
) -> Any:
    if not params.text.strip():
        _check([templates.issue("text", "required", "Falta decir qué cambia.")])
    queue = ctx.context.queue
    ticket = _ticket(ctx, params.id)
    predicted = _predict(ctx, ticket)
    change = queue.add_change(ticket.id, params.text.strip(), now=params.now, also=also)
    current = queue.get(ticket.id) or ticket
    target = ticket.id
    if current.state == "done":
        target = str(queue.add_change_ticket(ticket.id, change.id, change.text))
    elif params.now and current.state == "running":
        ctx.context.scheduler.interrupt(ticket.id)
    ctx.context.scheduler.kick()
    stored = next(c for c in queue.changes(ticket.id) if c.id == change.id)
    return {
        "change": {
            "id": stored.id, "text": stored.text, "state": stored.state, "effect": stored.effect,
            "new_ticket_id": stored.new_ticket_id, "created_at": stored.created_at, "applied_at": stored.applied_at,
        },
        "predicted": predicted,
        "ticket_id": target,
    }


@handler("ticket.change")
def ticket_change(ctx: RequestContext, params: s.TicketChangeParams) -> Any:
    return change(ctx, params)


@handler("ticket.answer")
def ticket_answer(ctx: RequestContext, params: s.TicketAnswerParams) -> Any:
    ticket = _ticket(ctx, params.id, "needs_you")
    if not params.text.strip():
        _check([templates.issue("text", "required", "Escribí una respuesta.")])
    if _question_kind(ticket) == "approval" and params.text.strip().lower() != "abandon":
        # Only ticket.approve and ticket.reject say which tree the user looked at.
        _check([templates.issue("text", "approval", "Este ticket espera que apruebes o rechaces el resultado.")])
    return _changed(ctx, ctx.context.queue.answer(ticket.id, params.text, interrupt_id=params.interrupt_id))


def _stopped(ctx: RequestContext, params: Any) -> tuple[Ticket, dict[str, Any]]:
    ticket = _ticket(ctx, params.id, "needs_you")
    question = ticket.question or {}
    if question.get("interrupt_id") != params.interrupt_id:
        raise RpcError("CONFLICT", "the ticket is waiting for something else now")
    return ticket, question


@handler("ticket.diagnose")
def ticket_diagnose(ctx: RequestContext, params: s.TicketDiagnoseParams) -> Any:
    """An agent that only reads looks for the reason, and the ticket stops again with what it found."""
    ticket, question = _stopped(ctx, params)
    if question.get("kind") not in rescue.ON_REQUEST:
        raise RpcError("BAD_STATE", "there is nothing to look into", state="needs_you", allowed=sorted(rescue.ON_REQUEST))
    return _changed(ctx, ctx.context.queue.answer(ticket.id, "", interrupt_id=params.interrupt_id, decision="diagnose"))


@handler("ticket.fix")
def ticket_fix(ctx: RequestContext, params: s.TicketFixParams) -> Any:
    """What is applied is what the worker stored with the question, which is what the user saw."""
    ticket, question = _stopped(ctx, params)
    changes = {c["kind"]: c for c in (question.get("context") or {}).get("changes") or []}
    if question.get("kind") not in rescue.ON_REQUEST or not changes:
        raise RpcError("BAD_STATE", "there is no fix to apply", state="needs_you", allowed=[])
    core = ctx.context
    stored = core.projects.get(str(ticket.project_id))
    doc = stored.doc
    update: dict[str, Any] = {}
    if "timeout" in changes:
        now = doc.check_timeout_s or core.config.sandbox.command_timeout_s
        if now not in (changes["timeout"]["from"], changes["timeout"]["to"]):
            raise RpcError("CONFLICT", "the time limit of the checks changed meanwhile")
        update["check_timeout_s"] = int(changes["timeout"]["to"])
    if "checks" in changes and not ticket.checks:
        if list(doc.checks) not in (list(changes["checks"]["from"]), list(changes["checks"]["to"])):
            raise RpcError("CONFLICT", "the checks of the project changed meanwhile")
        update["checks"] = [str(c) for c in changes["checks"]["to"]]
    if "path" in changes and changes["path"]["to"] not in doc.extra_ro_paths:
        update["extra_ro_paths"] = [*doc.extra_ro_paths, str(changes["path"]["to"])]
    if update:
        core.projects.update(doc.model_copy(update=update), stored.hash)
        with core.queue.transaction() as conn:
            core.queue.append_event(conn, None, "project", {"id": doc.id, "action": "updated"}, project_id=doc.id)
    return _changed(ctx, core.queue.answer(ticket.id, "", interrupt_id=params.interrupt_id, decision="fix"))


def _decide(ctx: RequestContext, params: Any, decision: str, text: str) -> Any:
    ticket = _ticket(ctx, params.id, "needs_you")
    question = ticket.question or {}
    if question.get("kind") != "approval" or (question.get("context") or {}).get("tree") != params.tree:
        raise RpcError("CONFLICT", "that result is not the one waiting for approval")
    return _changed(ctx, ctx.context.queue.answer(
        ticket.id, text, interrupt_id=params.interrupt_id, decision=decision,
    ))


@handler("ticket.approve")
def ticket_approve(ctx: RequestContext, params: s.TicketApproveParams) -> Any:
    return _decide(ctx, params, "approve", "approve")


@handler("ticket.reject")
def ticket_reject(ctx: RequestContext, params: s.TicketRejectParams) -> Any:
    if not params.feedback.strip():
        _check([templates.issue("feedback", "required", "Contá qué hay que cambiar.")])
    return _decide(ctx, params, "reject", params.feedback.strip())


# --- trying the result ----------------------------------------------------------------

@handler("ticket.try")
async def ticket_try(ctx: RequestContext, params: s.TicketTryParams) -> Any:
    ticket = _ticket(ctx, params.id, "needs_you")
    if _question_kind(ticket) != "approval":
        raise RpcError("BAD_STATE", "there is no result to try yet", state="needs_you", allowed=["approval"])
    project = ctx.context.projects.get(str(ticket.project_id)).doc
    if params.run and not project.try_command:
        raise RpcError("BAD_STATE", "the project has no try command", state="no_try_command", allowed=[])
    path, running = await ctx.context.trials.start(ticket, project, ticket.question["context"]["tree"], run=params.run)
    return {"path": str(path), "running": running}


@handler("ticket.try_stop")
async def ticket_try_stop(ctx: RequestContext, params: s.TicketTryStopParams) -> Any:
    await ctx.context.trials.stop(params.id)
    return {}
