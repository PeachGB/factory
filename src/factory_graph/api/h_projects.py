"""Handlers of section 3.5."""
from __future__ import annotations

import os
import sqlite3
from collections import Counter
from typing import Any

from .. import rescue
from ..contracts import WorkspaceError
from ..external import ExternalStore
from ..projects import RepoError, StoredProject, failure_detail
from . import schema as s
from .server import RequestContext, RpcError, handler


def view(ctx: RequestContext, stored: StoredProject) -> dict[str, Any]:
    queue = ctx.context.queue
    state = queue.project_state(stored.doc.id)
    running = queue.list(project_id=stored.doc.id, states=("running",), limit=1)
    issues = list(stored.issues)
    try:
        merge = ctx.context.merges.status(stored.doc)
    except Exception as exc:
        detail = " ".join(str(exc).split())[:500] or type(exc).__name__
        issues.append(
            s.Issue(
                path="merge", code="merge", severity="error",
                message=f"No se pudo leer el estado del merge: {detail}",
            )
        )
        merge = {"ahead": 0, "behind": 0, "tickets": [], "current": None}
    counts = queue.counts(stored.doc.id)
    counts["requests"] = len(ExternalStore(queue).list(
        stored.doc.id, states=("pending",), limit=100,
    ))
    return {
        "doc": stored.doc, "hash": stored.hash, "paused": state.paused, "pause_reason": state.pause_reason,
        "counts": counts, "active_ticket": running[0].id if running else None,
        "merge": merge, "issues": issues,
    }


def unregistered(ctx: RequestContext) -> list[dict[str, Any]]:
    """Repos of tickets added from the command line that no project covers."""
    with ctx.context.queue.transaction(immediate=False) as conn:
        rows = conn.execute(
            "SELECT repo FROM tickets WHERE project_id IS NULL AND repo IS NOT NULL "
            "AND state IN ('queued', 'running', 'needs_you', 'failed')",
        ).fetchall()
    return [{"repo": repo, "tickets": count} for repo, count in sorted(Counter(r["repo"] for r in rows).items())]


def _event(ctx: RequestContext, project_id: str, action: str) -> None:
    with ctx.context.queue.transaction() as conn:
        ctx.context.queue.append_event(conn, None, "project", {"id": project_id, "action": action}, project_id=project_id)


@handler("project.probe")
def probe(ctx: RequestContext, params: s.ProjectProbeParams) -> Any:
    return ctx.context.projects.probe(params.path)


@handler("project.list")
def project_list(ctx: RequestContext, _params: s.ProjectListParams) -> Any:
    cursor = ctx.context.queue.last_seq()
    return {
        "projects": [view(ctx, stored) for stored in ctx.context.projects.list()],
        "unregistered": unregistered(ctx),
        "cursor": cursor,
    }


@handler("project.add")
def add(ctx: RequestContext, params: s.ProjectAddParams) -> Any:
    stored = ctx.context.projects.add(params.doc)
    try:
        ctx.context.integration.refresh(stored.doc)
    except BaseException:
        try:
            ctx.context.projects.remove(stored.doc.id)
        except Exception:
            pass
        raise
    ctx.context.queue.adopt(stored.doc.repo, stored.doc.id)
    _event(ctx, stored.doc.id, "added")
    ctx.context.scheduler.kick()
    return view(ctx, stored)


@handler("project.create")
def create(ctx: RequestContext, params: s.ProjectCreateParams) -> Any:
    stored, new = ctx.context.projects.create(
        location=params.location, folder=params.folder, name=params.name,
        mode=params.mode, target_branch=params.target_branch, checks=params.checks,
    )
    integration = ctx.context.integration
    worktree = integration.path(stored.doc.id)
    had_folder = os.path.lexists(worktree)
    had_gitfile = os.path.lexists(worktree / ".git")
    try:
        integration.refresh(stored.doc)
        ctx.context.queue.adopt(stored.doc.repo, stored.doc.id)
        _event(ctx, stored.doc.id, "added")
    except BaseException as exc:
        # The worktree first, while its repository still exists.
        integration.discard_new(stored.doc.id, new.path, had_folder=had_folder, had_gitfile=had_gitfile)
        try:
            ctx.context.projects.discard(stored.doc.id)
        except Exception:
            pass
        new.undo()
        if isinstance(exc, (OSError, WorkspaceError, sqlite3.Error)):
            detail = failure_detail(exc)
            raise RepoError("create_failed", f"could not create the project: {detail}", detail=detail) from exc
        raise
    ctx.context.scheduler.kick()
    return view(ctx, stored)


@handler("project.update")
def update(ctx: RequestContext, params: s.ProjectUpdateParams) -> Any:
    previous = ctx.context.projects.get(params.doc.id)
    stored = ctx.context.projects.update(params.doc, params.base_hash, has_worktrees=ctx.context.integration.has_worktrees)
    try:
        ctx.context.integration.refresh(stored.doc)
    except BaseException:
        try:
            ctx.context.projects.update(previous.doc, stored.hash)
        except Exception:
            pass
        raise
    _event(ctx, stored.doc.id, "updated")
    ctx.context.scheduler.kick()
    return view(ctx, stored)


@handler("project.remove")
def remove(ctx: RequestContext, params: s.ProjectRemoveParams) -> Any:
    """Forgets the project. Its branches, commits and tickets stay; its open branch merges end."""
    stored = ctx.context.projects.get(params.id)
    if ctx.context.queue.list(project_id=params.id, states=("running",), limit=1):
        raise RpcError("BAD_STATE", "a ticket of this project is running", state="running", allowed=["idle"])
    ctx.context.projects.remove(params.id)
    ExternalStore(ctx.context.queue).discard_project(params.id)
    ctx.context.branches.removed(stored.doc)
    ctx.context.integration.remove(stored.doc)
    rescue.forget(ctx.context.state_dir, params.id)
    _event(ctx, params.id, "removed")
    return {}


@handler("project.pause")
def pause(ctx: RequestContext, params: s.ProjectPauseParams) -> Any:
    stored = ctx.context.projects.get(params.id)
    if params.paused:
        ctx.context.queue.pause(params.id)
    else:
        ctx.context.queue.resume(params.id)
        ctx.context.scheduler.kick()
    return view(ctx, stored)
