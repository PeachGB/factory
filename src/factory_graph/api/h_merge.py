"""Handlers of section 3.11."""
from __future__ import annotations

from typing import Any

from . import schema as s
from .server import RequestContext, RpcError, handler


def _project_of(ctx: RequestContext, ticket_id: str) -> Any:
    merge = ctx.context.queue.get_merge(ticket_id)
    if merge is None:
        raise RpcError("NOT_FOUND", f"merge not found: {ticket_id}", what="merge", id=ticket_id)
    return ctx.context.projects.get(merge.project_id).doc


@handler("merge.status")
def status(ctx: RequestContext, params: s.MergeStatusParams) -> Any:
    return ctx.context.merges.status(ctx.context.projects.get(params.project_id).doc)


@handler("merge.prepare")
def prepare(ctx: RequestContext, params: s.MergePrepareParams) -> Any:
    merge = ctx.context.merges.prepare(ctx.context.projects.get(params.project_id).doc)
    ctx.context.scheduler.kick()
    return merge


@handler("merge.apply")
def apply(ctx: RequestContext, params: s.MergeApplyParams) -> Any:
    return ctx.context.merges.apply(_project_of(ctx, params.ticket_id), params.ticket_id, params.merge_sha)


@handler("merge.join")
def join(ctx: RequestContext, params: s.MergeJoinParams) -> Any:
    """DevOps joins the user's uncommitted changes with a merge of either kind that changes the same lines."""
    row = ctx.context.queue.get_branch_merge(params.ticket_id) or ctx.context.queue.get_merge(params.ticket_id)
    if row is None:
        raise RpcError("NOT_FOUND", f"merge not found: {params.ticket_id}", what="merge", id=params.ticket_id)
    project = ctx.context.projects.get(row.project_id).doc
    merge = ctx.context.branches.join(
        project, params.ticket_id, params.merge_sha, lambda: ctx.context.projects.get(row.project_id).doc,
    )
    ctx.context.scheduler.kick()
    return merge


@handler("merge.discard")
def discard(ctx: RequestContext, params: s.MergeDiscardParams) -> Any:
    project = _project_of(ctx, params.ticket_id)
    ticket = ctx.context.queue.get(params.ticket_id)
    if ticket is not None and ticket.state in ("queued", "running", "needs_you", "failed"):
        ctx.context.queue.cancel(ticket.id)
        ctx.context.scheduler.interrupt(ticket.id)
    ctx.context.merges.discard(project, params.ticket_id)
    return {}
