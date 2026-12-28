"""Handlers for merging the user's local branches (section 1)."""
from __future__ import annotations

from typing import Any

from . import schema as s
from .server import RequestContext, RpcError, handler


def _again(ctx: RequestContext, project_id: str) -> Any:
    """The project as it is once its lock is held: it can change, or go, while the branches are being checked."""
    return lambda: ctx.context.projects.get(project_id).doc


def _project_of(ctx: RequestContext, ticket_id: str) -> Any:
    merge = ctx.context.queue.get_branch_merge(ticket_id)
    if merge is None:
        raise RpcError("NOT_FOUND", f"merge not found: {ticket_id}", what="merge", id=ticket_id)
    return ctx.context.projects.get(merge.project_id).doc


@handler("branch.list")
def branch_list(ctx: RequestContext, params: s.BranchListParams) -> Any:
    project = ctx.context.projects.get(params.project_id).doc
    return ctx.context.branches.branches(project, params.target)


@handler("branch_merge.list")
def branch_merge_list(ctx: RequestContext, params: s.BranchMergeListParams) -> Any:
    project = ctx.context.projects.get(params.project_id).doc
    return {"merges": ctx.context.branches.active(project)}


@handler("branch_merge.get")
def branch_merge_get(ctx: RequestContext, params: s.BranchMergeGetParams) -> Any:
    merge = ctx.context.queue.get_branch_merge(params.ticket_id)
    if merge is None:
        return {"merge": None}
    project = ctx.context.projects.get(merge.project_id).doc
    return {"merge": ctx.context.branches.get(project, params.ticket_id)}


@handler("branch_merge.create")
def branch_merge_create(ctx: RequestContext, params: s.BranchMergeCreateParams) -> Any:
    project = ctx.context.projects.get(params.project_id).doc
    merge = ctx.context.branches.create(
        project, params.target, params.sources, params.client_key, _again(ctx, project.id),
    )
    ctx.context.scheduler.kick()
    return merge


@handler("branch_merge.renew")
def branch_merge_renew(ctx: RequestContext, params: s.BranchMergeRenewParams) -> Any:
    project = _project_of(ctx, params.ticket_id)
    merge = ctx.context.branches.renew(project, params.ticket_id, _again(ctx, project.id))
    ctx.context.scheduler.kick()
    return merge


@handler("branch_merge.apply")
def branch_merge_apply(ctx: RequestContext, params: s.BranchMergeApplyParams) -> Any:
    project = _project_of(ctx, params.ticket_id)
    return ctx.context.branches.apply(project, params.ticket_id, params.merge_sha)


@handler("branch_merge.discard")
def branch_merge_discard(ctx: RequestContext, params: s.BranchMergeDiscardParams) -> Any:
    project = _project_of(ctx, params.ticket_id)
    ticket = ctx.context.queue.get(params.ticket_id)
    if ticket is not None and ticket.state in ("queued", "running", "needs_you", "failed"):
        ctx.context.queue.cancel(ticket.id)
        ctx.context.scheduler.interrupt(ticket.id)
    ctx.context.branches.discard(project, params.ticket_id)
    return {}
