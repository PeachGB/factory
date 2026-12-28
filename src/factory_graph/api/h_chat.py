"""Handlers of section 3.10, and the review of a ticket before it exists (ticket.preflight)."""
from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from .. import proposals, templates
from ..chat import CONFIRMING, ChatStore, JobRecord
from ..queue import StateError
from .schema import (
    METHODS, ChatArchiveParams, ChatCreateParams, ChatMessagesParams, ChatSendParams, ChatSetModelParams,
    ChatThreadsParams, JobCancelParams, JobGetParams, ProposalConfirmParams, ProposalDismissParams,
    TicketPreflightParams,
)
from .server import HANDLERS, RequestContext, RpcError, handler

MAX_WAITING_JOBS = 8

# Proposals being confirmed right now. Only touched from the service's loop.
_confirming = CONFIRMING


def _invalid(issues: list[Any]) -> RpcError:
    return RpcError("INVALID_PARAMS", "invalid params", issues=[i.model_dump(exclude_none=True) for i in issues])


def _job(job: JobRecord) -> dict[str, Any]:
    return {"id": job.id, "kind": job.kind, "state": job.state, "result": job.result, "error": job.error}


def _need_project(ctx: RequestContext, project_id: str) -> None:
    ctx.context.projects.get(project_id)


def _need_room(ctx: RequestContext) -> None:
    with ctx.context.queue.transaction(immediate=False) as conn:
        waiting = conn.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued', 'running')").fetchone()[0]
    if waiting >= MAX_WAITING_JOBS:
        raise RpcError("LIMIT", "too many jobs are waiting", what="jobs")


@handler("chat.threads")
def threads(ctx: RequestContext, params: ChatThreadsParams) -> Any:
    return {"threads": ChatStore(ctx.context.queue).threads(params.project_id)}


@handler("chat.create")
def create(ctx: RequestContext, params: ChatCreateParams) -> Any:
    _need_project(ctx, params.project_id)
    return ChatStore(ctx.context.queue).create_thread(params.project_id)


@handler("chat.archive")
def archive(ctx: RequestContext, params: ChatArchiveParams) -> Any:
    store = ChatStore(ctx.context.queue)
    job = store.pending_job(params.thread_id)
    store.archive(params.thread_id)
    if job is not None:
        scheduler = getattr(ctx.context, "scheduler", None)
        if scheduler is not None:
            scheduler.cancel_job(job.id)
    return {}


@handler("chat.set_model")
def set_model(ctx: RequestContext, params: ChatSetModelParams) -> Any:
    store = ChatStore(ctx.context.queue)
    store.project_of(params.thread_id)
    if params.model is not None:
        provider = params.model.split("/", 1)[0]
        if provider not in ctx.context.config.providers:
            raise _invalid([templates.issue(
                "model", "unknown_provider", f"El proveedor '{provider}' no está configurado.",
            )])
    return store.set_model(params.thread_id, params.model)


@handler("chat.messages")
def messages(ctx: RequestContext, params: ChatMessagesParams) -> Any:
    store = ChatStore(ctx.context.queue)
    cursor = ctx.context.queue.last_seq()       # before reading: an event in between is seen twice, never missed
    found = store.messages(params.thread_id, before=params.before, limit=params.limit)
    job = store.last_job(params.thread_id)
    return {"messages": found, "pending_job": None if job is None else _job(job), "cursor": cursor}


@handler("chat.send")
def send(ctx: RequestContext, params: ChatSendParams) -> Any:
    if not params.text.strip():
        raise _invalid([templates.issue("text", "required", "Escribí un mensaje.")])
    _need_room(ctx)
    store = ChatStore(ctx.context.queue)
    _need_project(ctx, store.project_of(params.thread_id))
    try:
        message_id, job_id = store.send(params.thread_id, params.text)
    except StateError as exc:
        raise RpcError("BAD_STATE", str(exc), state="running", allowed=["done", "failed", "cancelled"]) from exc
    ctx.context.scheduler.kick()
    return {"message_id": message_id, "job_id": job_id}


@handler("ticket.preflight")
def preflight(ctx: RequestContext, params: TicketPreflightParams) -> Any:
    issues = templates.validate(params.template, params.title, params.fields)
    # A gap in the form is what the review is for; only text that cannot be read stops it.
    issues = [issue for issue in issues if issue.code != "required" or issue.path == "title"]
    if issues:
        raise _invalid(issues)
    _need_project(ctx, params.project_id)
    _need_room(ctx)
    job_id = ChatStore(ctx.context.queue).create_preflight(
        params.project_id, {"template": params.template, "title": params.title, "fields": params.fields},
    )
    ctx.context.scheduler.kick()
    return {"job_id": job_id}


@handler("job.get")
def job_get(ctx: RequestContext, params: JobGetParams) -> Any:
    return _job(ChatStore(ctx.context.queue).job(params.id))


@handler("job.cancel")
def job_cancel(ctx: RequestContext, params: JobCancelParams) -> Any:
    ctx.context.scheduler.cancel_job(params.id)
    return _job(ChatStore(ctx.context.queue).job(params.id))


async def _call(ctx: RequestContext, method: str, params: BaseModel) -> Any:
    fn = HANDLERS[method]
    result = await fn(ctx, params) if inspect.iscoroutinefunction(fn) else await asyncio.to_thread(fn, ctx, params)
    return METHODS[method].result.model_validate(
        result.model_dump(mode="json", by_alias=True) if isinstance(result, BaseModel) else result
    ).model_dump(mode="json", by_alias=True)


def _proposal_context(ctx: RequestContext, project_id: str, thread_id: str) -> proposals.Context:
    core = ctx.context
    return proposals.Context(
        queue=core.queue, projects=core.projects, branches=core.branches, docs=core.docs,
        config=core.config, project_id=project_id, thread_id=thread_id,
    )


def _stored_result(kind: str, result: Any) -> dict[str, Any]:
    """Only what links a decided proposal to its ticket; never a whole document or a conversation id."""
    if not isinstance(result, Mapping):
        return {}
    if kind == "ticket.create":
        return {"id": result["id"]} if result.get("id") else {}
    if kind == "ticket.change":
        return {"id": result["ticket_id"]} if result.get("ticket_id") else {}
    if result.get("ticket_id"):
        return {"ticket_id": result["ticket_id"]}
    if kind.startswith("ticket.") and result.get("id"):
        return {"ticket_id": result["id"]}
    return {}


@handler("proposal.confirm")
async def confirm(ctx: RequestContext, params: ProposalConfirmParams) -> Any:
    """Does what the API method does, once, with the params the user saw or edited."""
    if params.id in _confirming:
        raise RpcError("BAD_STATE", "this proposal is being confirmed", state="confirming", allowed=["pending"])
    _confirming.add(params.id)
    try:
        store = ChatStore(ctx.context.queue)
        proposal, thread_id, project_id = await asyncio.to_thread(store.proposal, params.id)
        if proposal["state"] != "pending":
            raise RpcError(
                "BAD_STATE", "this proposal was already decided", state=proposal["state"], allowed=["pending"],
            )
        kind = proposal["kind"]
        if kind == "open":
            raise RpcError(
                "BAD_STATE", "this proposal only opens a screen", state="pending", allowed=[],
            )
        context = _proposal_context(ctx, project_id, thread_id)
        try:
            wanted, issues = await asyncio.to_thread(
                proposals.ready, kind, proposal["params"], params.params, context,
            )
        except proposals.Stale as exc:
            raise RpcError("CONFLICT", "this proposal changed since it was prepared") from exc
        if issues:
            raise _invalid(issues)
        extra = (
            {"client_key": f"proposal-{params.id}"} if kind in ("ticket.create", "branch_merge.create") else {}
        )
        try:
            model = METHODS[kind].params.model_validate({**wanted, **extra})
        except ValidationError as exc:      # ready accepted the same values
            raise RpcError("INVALID_PARAMS", "invalid params", issues=[]) from exc
        result = await _call(ctx, kind, model)
        stored = proposals.edited_params(kind, proposal["params"], params.params)
        decided = await asyncio.to_thread(
            store.decide, params.id, "confirmed", params=stored, result=_stored_result(kind, result),
        )
        return {"proposal": decided, "result": result}
    finally:
        _confirming.discard(params.id)


@handler("proposal.dismiss")
def dismiss(ctx: RequestContext, params: ProposalDismissParams) -> Any:
    if params.id in _confirming:
        raise RpcError("BAD_STATE", "this proposal is being confirmed", state="confirming", allowed=["pending"])
    try:
        return ChatStore(ctx.context.queue).decide(params.id, "dismissed")
    except StateError as exc:
        raise RpcError("BAD_STATE", str(exc), state="decided", allowed=["pending"]) from exc
