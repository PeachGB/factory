"""Handlers for external chats and their requests (sections 3.13, 4 and 5)."""
from __future__ import annotations

from typing import Any

from .. import external, templates
from ..docstore import NotFound
from ..queue import StateError, Ticket
from . import h_projects, h_tickets
from . import schema as s
from .server import RequestContext, RpcError, handler


def _check(issues: list[Any]) -> None:
    if issues:
        raise RpcError(
            "INVALID_PARAMS", "invalid params",
            issues=[issue.model_dump(mode="json", exclude_none=True) for issue in issues],
        )


def _text_issues(path: str, value: Any) -> list[Any]:
    issues: list[Any] = []
    if isinstance(value, str):
        if external.hidden(value) is not None:
            issues.append(templates.issue(path, "invisible", "Tiene un carácter invisible."))
        if external.blank(value):
            issues.append(templates.issue(path, "blank", "Tiene demasiado espacio en blanco."))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            issues.extend(_text_issues(f"{path}.{index}", item))
    return issues


def _store(ctx: RequestContext) -> external.ExternalStore:
    return external.ExternalStore(ctx.context.queue)


def _client(ctx: RequestContext) -> str:
    return ctx.connection.external or ""


def _waiting(ticket: Ticket | None) -> str | None:
    if ticket is None or ticket.state != "needs_you":
        return None
    question = ticket.question if isinstance(ticket.question, dict) else {}
    return "approval" if question.get("kind") == "approval" else "answer"


def _new_ticket_id(queue: Any, change_id: int | None) -> str | None:
    if change_id is None:
        return None
    with queue.transaction(immediate=False) as conn:
        row = conn.execute(
            "SELECT new_ticket_id FROM changes WHERE id = ?", (change_id,),
        ).fetchone()
    return None if row is None else row["new_ticket_id"]


def _status(ctx: RequestContext, row: dict[str, Any], repeated: bool) -> dict[str, Any]:
    queue = ctx.context.queue
    kind = row["kind"]
    if kind == "checks":
        return {
            "request_id": row["id"], "request_state": row["state"], "kind": "checks",
            "project_id": row["project_id"], "title": external.plain(row["title"], 200),
            "ticket_id": None, "new_ticket_id": None,
            "ticket_state": None, "waiting_for": None, "repeated": repeated,
        }
    if kind == "ticket":
        ticket_id = row["ticket_id"]
        ticket = queue.get(ticket_id) if ticket_id else None
        return {
            "request_id": row["id"], "request_state": row["state"], "kind": "ticket",
            "project_id": row["project_id"], "title": external.plain(row["title"], 200),
            "ticket_id": ticket_id, "new_ticket_id": None,
            "ticket_state": ticket.state if ticket is not None else None,
            "waiting_for": _waiting(ticket), "repeated": repeated,
        }
    new_ticket_id = _new_ticket_id(queue, row["change_id"])
    current_id = new_ticket_id or row["ticket_id"]
    ticket = queue.get(current_id) if current_id else None
    return {
        "request_id": row["id"], "request_state": row["state"], "kind": "change",
        "project_id": row["project_id"], "title": external.plain(row["title"], 200),
        "ticket_id": row["ticket_id"], "new_ticket_id": new_ticket_id,
        "ticket_state": ticket.state if ticket is not None else None,
        "waiting_for": _waiting(ticket), "repeated": repeated,
    }


def _outcome(ticket: Ticket | None) -> str | None:
    if ticket is None:
        return None
    if ticket.state == "cancelled":
        return "cancelled"
    if ticket.state == "failed":
        return "on_retry"
    if ticket.kind == "merge" or ticket.state in ("done", "split") or (
        ticket.state == "running" and ticket.stage == "integrate"
    ):
        return "new_ticket"
    if ticket.state == "needs_you":
        question = ticket.question if isinstance(ticket.question, dict) else {}
        return "after_approval" if question.get("kind") == "approval" else "after_answer"
    if ticket.state in ("queued", "running"):
        return "applied"
    return None


@handler("external.projects")
def projects(ctx: RequestContext, _params: s.ExternalProjectsParams) -> Any:
    items = ctx.context.projects.list()
    return {
        "projects": [
            {"id": stored.doc.id, "name": stored.doc.name}
            for stored in items[:200]
        ],
    }


@handler("external.create")
def create(ctx: RequestContext, params: s.ExternalCreateParams) -> Any:
    project = ctx.context.projects.get(params.project_id).doc
    issues = templates.validate(params.template, params.title, params.fields)
    issues.extend(_text_issues("title", params.title))
    for key, value in params.fields.items():
        issues.extend(_text_issues(f"fields.{key}", value))
    if not issues:
        rendered = templates.render(params.template, params.fields)
        if len(params.title) + len(rendered) > external.MAX_CHARS:
            issues.append(templates.issue("fields", "too_long", "El pedido es demasiado largo."))
    _check(issues)
    title = params.title.strip()
    body = {"template": params.template, "fields": params.fields}
    try:
        row, repeated = _store(ctx).create(
            kind="ticket", project_id=project.id, title=title, body=body,
            client=_client(ctx),
        )
    except external.TooMany as exc:
        raise RpcError("LIMIT", str(exc), what=exc.what) from None
    return _status(ctx, row, repeated)


@handler("external.change")
def change(ctx: RequestContext, params: s.ExternalChangeParams) -> Any:
    issues = _text_issues("text", params.text)
    if len(params.text) > external.MAX_CHARS:
        issues.append(templates.issue("text", "too_long", "El cambio es demasiado largo."))
    if not params.text.strip():
        issues.append(templates.issue("text", "required", "Falta decir qué cambia."))
    _check(issues)
    queue = ctx.context.queue
    ticket = queue.get(params.id)
    if (
        ticket is None
        or ticket.kind == "merge"
        or ticket.project_id is None
    ):
        raise RpcError("NOT_FOUND", f"ticket not found: {params.id}", what="ticket", id=params.id)
    try:
        ctx.context.projects.get(ticket.project_id)
    except NotFound:
        raise RpcError("NOT_FOUND", f"ticket not found: {params.id}", what="ticket", id=params.id) from None
    if ticket.state == "cancelled":
        raise RpcError(
            "BAD_STATE", "that ticket was cancelled and takes no changes",
            state="cancelled", allowed=[],
        )
    body = {"text": params.text.strip()}
    try:
        row, repeated = _store(ctx).create(
            kind="change", project_id=ticket.project_id, ticket_id=ticket.id,
            title=ticket.title, body=body, client=_client(ctx),
        )
    except external.TooMany as exc:
        raise RpcError("LIMIT", str(exc), what=exc.what) from None
    return _status(ctx, row, repeated)


@handler("external.checks")
def checks(ctx: RequestContext, params: s.ExternalChecksParams) -> Any:
    """File a request to replace the project's checks. Commands run on the user's machine, so the user confirms."""
    project = ctx.context.projects.get(params.project_id).doc
    wanted = [command.strip() for command in params.checks]
    issues = _text_issues("checks", wanted)
    if sum(len(command) for command in wanted) > external.MAX_CHARS:
        issues.append(templates.issue("checks", "too_long", "Los checks son demasiado largos."))
    candidate = project.model_copy(update={"checks": wanted})
    issues.extend(ctx.context.projects.validate(candidate))
    _check(issues)
    body = {"checks": wanted, "base_checks": list(project.checks)}
    try:
        row, repeated = _store(ctx).create(
            kind="checks", project_id=project.id, title="", body=body,
            client=_client(ctx),
        )
    except external.TooMany as exc:
        raise RpcError("LIMIT", str(exc), what=exc.what) from None
    return _status(ctx, row, repeated)


@handler("external.status")
def status(ctx: RequestContext, params: s.ExternalStatusParams) -> Any:
    queue = ctx.context.queue
    store = _store(ctx)
    row = store.get(params.id)
    if row is not None:
        return _status(ctx, row, False)
    ticket = queue.get(params.id)
    if ticket is not None:
        with queue.transaction(immediate=False) as conn:
            made = conn.execute(
                "SELECT * FROM requests WHERE kind = 'ticket' AND state = 'confirmed' "
                "AND ticket_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (ticket.id,),
            ).fetchone()
        if made is not None:
            return _status(ctx, store._row(made), False)
        if ticket.project_id is None:
            raise RpcError("NOT_FOUND", f"ticket not found: {params.id}", what="ticket", id=params.id)
        return {
            "request_id": None, "request_state": None, "kind": None,
            "project_id": ticket.project_id,
            "title": external.plain(ticket.title, 200),
            "ticket_id": ticket.id, "new_ticket_id": None,
            "ticket_state": ticket.state, "waiting_for": _waiting(ticket),
            "repeated": False,
        }
    what = "request" if params.id.startswith("r-") else "ticket"
    raise RpcError("NOT_FOUND", f"{what} not found: {params.id}", what=what, id=params.id)


@handler("request.list")
def request_list(ctx: RequestContext, params: s.RequestListParams) -> Any:
    current_checks = list(ctx.context.projects.get(params.project_id).doc.checks)
    queue = ctx.context.queue
    rows = _store(ctx).list(
        params.project_id, ticket_id=params.ticket_id, states=params.states,
    )
    requests = []
    for row in rows:
        body = row["body"]
        kind = row["kind"]
        template = body.get("template") if kind == "ticket" else None
        outcome = None
        checks = None
        checks_changed = None
        if kind == "checks":
            checks = [str(command) for command in body.get("checks") or []]
            text = "\n".join(checks)
            base = [str(command) for command in body.get("base_checks") or []]
            checks_changed = base != current_checks
        elif kind == "ticket":
            text = templates.render(template, body.get("fields") or {})
        else:
            text = str(body.get("text") or "")
            target = queue.get(row["ticket_id"]) if row["ticket_id"] else None
            outcome = _outcome(target)
        requests.append({
            "id": row["id"], "kind": kind, "state": row["state"],
            "project_id": row["project_id"], "ticket_id": row["ticket_id"],
            "title": row["title"], "template": template, "text": text,
            "client": row["client"], "created_at": row["created_at"],
            "decided_at": row["decided_at"], "outcome": outcome,
            "checks": checks, "checks_changed": checks_changed,
        })
    return {"requests": requests}


def _settle_checks(queue: Any, store: external.ExternalStore, request_id: str) -> None:
    try:
        with queue.transaction() as conn:
            store.settle(conn, request_id, "confirmed")
    except StateError:
        raise RpcError(
            "BAD_STATE", "request changed meanwhile", state="changed", allowed=["pending"],
        ) from None


def _confirm_checks(
    ctx: RequestContext, row: dict[str, Any], store: external.ExternalStore,
) -> dict[str, Any]:
    """Save the request's commands as the project's checks, unless those moved since it was filed.

    The project is written through the project update path: its validation, its "updated"
    event, the integration refresh and the scheduler kick. `start` means nothing here.
    """
    queue = ctx.context.queue
    stored = ctx.context.projects.get(row["project_id"])
    current = list(stored.doc.checks)
    body = row["body"]
    proposed = [str(command) for command in body.get("checks") or []]
    base = [str(command) for command in body.get("base_checks") or []]
    if current == proposed:
        # Already applied; a second confirm only settles the request.
        _settle_checks(queue, store, row["id"])
        return {"ticket_id": None}
    if current != base:
        raise RpcError(
            "CONFLICT", "the project's checks changed since the request was filed",
        )
    candidate = stored.doc.model_copy(update={"checks": proposed})
    h_projects.update(ctx, s.ProjectUpdateParams(doc=candidate, base_hash=stored.hash))
    _settle_checks(queue, store, row["id"])
    return {"ticket_id": None}


@handler("request.confirm")
def confirm(ctx: RequestContext, params: s.RequestConfirmParams) -> Any:
    queue = ctx.context.queue
    store = _store(ctx)
    row = store.get(params.id)
    if row is None:
        raise RpcError("NOT_FOUND", f"request not found: {params.id}", what="request", id=params.id)
    if row["state"] != "pending":
        raise RpcError(
            "BAD_STATE", f"request is {row['state']}",
            state=row["state"], allowed=["pending"],
        )
    if row["kind"] == "checks":
        return _confirm_checks(ctx, row, store)
    if row["kind"] == "ticket":
        body = row["body"]
        create_params = s.TicketCreateParams(
            project_id=row["project_id"], template=body["template"],
            title=row["title"], fields=body["fields"], priority="normal",
            assumptions=[], answers=[], start=params.start, client_key=None,
        )

        def also(conn: Any, ticket_id: str) -> None:
            store.settle(conn, row["id"], "confirmed", ticket_id=ticket_id)

        made = h_tickets.create(ctx, create_params, also=also)
        return {"ticket_id": made["id"]}
    target_id = row["ticket_id"]
    target = queue.get(target_id) if target_id else None
    if target is None:
        raise RpcError("NOT_FOUND", f"ticket not found: {target_id}", what="ticket", id=str(target_id))
    if target.state == "cancelled":
        raise RpcError(
            "BAD_STATE", "that ticket was cancelled and takes no changes",
            state="cancelled", allowed=[],
        )
    change_params = s.TicketChangeParams(id=target.id, text=row["body"]["text"], now=False)

    def also_change(conn: Any, change_id: int) -> None:
        store.settle(conn, row["id"], "confirmed", change_id=change_id)

    made = h_tickets.change(ctx, change_params, also=also_change)
    return {"ticket_id": made["ticket_id"]}


@handler("request.discard")
def discard(ctx: RequestContext, params: s.RequestDiscardParams) -> Any:
    queue = ctx.context.queue
    store = _store(ctx)
    row = store.get(params.id)
    if row is None:
        raise RpcError("NOT_FOUND", f"request not found: {params.id}", what="request", id=params.id)
    if row["state"] != "pending":
        raise RpcError(
            "BAD_STATE", f"request is {row['state']}",
            state=row["state"], allowed=["pending"],
        )
    try:
        with queue.transaction() as conn:
            store.settle(conn, params.id, "discarded")
    except StateError:
        raise RpcError(
            "BAD_STATE", "request changed meanwhile", state="changed", allowed=["pending"],
        ) from None
    return {}
