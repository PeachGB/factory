"""What the chat may propose: preparing it when the answer arrives and confirming it later.

The model names things; the service writes commits, question ids and current values into the stored
proposal. `prepare` runs once in the job process, `ready` runs on the user's click with the stored facts.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from . import bundle, templates
from .api.schema import METHODS, Issue, ProjectDoc, TicketAnswerParams
from .branchdesk import ReadsBusy
from .chat import ChatStore, UnknownError
from .contracts import WorkspaceError, shown
from .docstore import Invalid, NotFound, valid_id
from .mergeflow import MergeError
from .queue import ConflictError

OLD_KINDS = (
    "ticket.create", "ticket.change", "ticket.start", "ticket.cancel", "ticket.retry", "ticket.priority",
)
NEW_KINDS = (
    "ticket.interrupt", "ticket.answer", "ticket.reject",
    "branch_merge.create", "branch_merge.renew", "branch_merge.discard",
    "merge.prepare", "merge.discard",
    "project.update", "project.pause", "project.remove",
    "chat.set_model", "open",
)
PROPOSABLE = OLD_KINDS + NEW_KINDS

OPEN_SCREENS = (
    "ticket", "merge", "project-settings", "agents", "pipelines", "settings", "add-project",
    "new-agent", "new-pipeline",
)
PROJECT_FIELDS = (
    "name", "mode", "target_branch", "integration_branch", "checks", "network",
    "try_command", "try_network", "extra_ro_paths",
    "pipeline", "research_pipeline", "devops_pipeline",
)
_PIPELINE_FIELDS = ("pipeline", "research_pipeline", "devops_pipeline")
EDITABLE = {"ticket.create": "title", "ticket.answer": "text", "ticket.reject": "feedback"}
# What the model may never set: the service pins these or takes them from the conversation.
_DROPPED = frozenset({
    "seen", "from", "interrupt_id", "tree", "commit", "commits", "sha",
    "project_id", "thread_id", "client_key",
})


class Stale(Exception):
    """A pinned fact changed between prepare and confirm: the proposal cannot be confirmed."""

    def __init__(self, paths: Sequence[str] = (), message: str = "the proposal changed since it was prepared") -> None:
        super().__init__(message)
        self.paths = list(paths)


@dataclass(frozen=True)
class Context:
    queue: Any
    projects: Any
    branches: Any
    docs: Any
    config: Any
    project_id: str
    thread_id: str


def _issue(path: str, code: str, message: str) -> Issue:
    return Issue(path=path, code=code, message=message, severity="error")


def _invalid(path: str, message: str = "El valor no es válido.") -> Issue:
    return _issue(path, "invalid", message)


def _required(path: str, message: str = "Falta completar este dato.") -> Issue:
    return _issue(path, "required", message)


def _validation_issues(exc: ValidationError, prefix: str = "") -> list[Issue]:
    issues = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ()) if part != "__root__")
        path = ".".join(part for part in (prefix, loc) if part) or "$"
        issues.append(_issue(path, str(error.get("type", "invalid")), str(error.get("msg", "invalid"))))
    return issues


def _clean(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in raw.items() if key not in _DROPPED}


def _extra_keys(data: Mapping[str, Any], allowed: Sequence[str]) -> list[Issue]:
    issues = []
    for key in data:
        if key not in allowed:
            issues.append(_issue(str(key), "extra", "Esa propuesta trae un dato que no corresponde."))
    return issues


def _project_doc(context: Context) -> tuple[Any | None, list[Issue]]:
    try:
        return context.projects.get(context.project_id).doc, []
    except NotFound:
        return None, [_issue("$", "not_found", "El proyecto no existe.")]
    except Invalid as exc:
        return None, list(exc.issues) or [_issue("$", "not_found", "El proyecto no se puede leer.")]


def _ticket_of(context: Context, ticket_id: Any, issues: list[Issue]) -> Any | None:
    if not isinstance(ticket_id, str) or not valid_id(ticket_id):
        issues.append(_invalid("id", "Ese id de ticket no es válido."))
        return None
    ticket = context.queue.get(ticket_id)
    if ticket is None or ticket.project_id != context.project_id:
        issues.append(_issue("id", "not_found", "Ese ticket no es de este proyecto."))
        return None
    return ticket


def _branches(context: Context, project: Any, target: str | None = None) -> tuple[Any | None, list[Issue]]:
    try:
        return context.branches.branches(project, target), []
    except (WorkspaceError, ReadsBusy):
        return None, [_issue("$", "branches_unavailable", "No se pudieron leer las ramas del repositorio.")]


def _branch_missing(name: str) -> Issue:
    return _issue(name, "branch_missing", f"La rama '{name}' no existe.")


def _branch_refused(name: str, reason: str) -> Issue:
    return _issue(name, f"branch_{reason}", f"La rama '{name}' no se puede usar: {reason}.")


def _ticket_create(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    filled = {
        "template": "feature", "fields": {}, "priority": "normal", "assumptions": [], "answers": [],
        "start": False, **data, "project_id": context.project_id,
    }
    filled["answers"] = []        # the model never speaks as the user
    filled.pop("client_key", None)
    for key in ("seen", "from", "interrupt_id", "tree", "commit", "commits", "sha", "thread_id"):
        filled.pop(key, None)
    try:
        parsed = METHODS["ticket.create"].params.model_validate(filled)
    except ValidationError as exc:
        return filled, _validation_issues(exc)
    filled = parsed.model_dump(mode="json", exclude_none=True)
    issues = templates.validate(
        filled["template"], filled["title"], filled["fields"],
        assumptions=filled["assumptions"], answers=filled["answers"],
    )
    return filled, issues


def _ticket_simple(kind: str, data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    try:
        parsed = METHODS[kind].params.model_validate(data)
    except ValidationError as exc:
        return dict(data), _validation_issues(exc)
    filled = parsed.model_dump(mode="json", exclude_none=True)
    issues: list[Issue] = []
    ticket = _ticket_of(context, filled.get("id"), issues)
    if ticket is not None and kind == "ticket.change" and not filled["text"].strip():
        issues.append(_required("text", "Falta decir qué cambia."))
    return filled, issues


def _ticket_answer(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("id", "text"))
    try:
        parsed = TicketAnswerParams.model_validate({k: v for k, v in data.items() if k in ("id", "text")})
    except ValidationError as exc:
        return dict(data), issues + _validation_issues(exc)
    filled = parsed.model_dump(mode="json", exclude_none=True)
    text = filled["text"]
    if not text.strip():
        issues.append(_required("text", "Escribí una respuesta."))
    elif text.strip().lower() == "abandon":
        issues.append(_issue("text", "abandon_word", "Para abandonar, usá la tarjeta de cancelar el ticket."))
    ticket = _ticket_of(context, filled["id"], issues)
    if ticket is None or issues:
        return filled, issues
    question = ticket.question if ticket.state == "needs_you" and isinstance(ticket.question, Mapping) else None
    if question is None:
        issues.append(_issue("id", "no_question", "El ticket no está esperando una respuesta."))
        return filled, issues
    kind = str(question.get("kind") or "question")
    if kind == "approval":
        issues.append(_issue("id", "approval", "Este ticket espera que apruebes o rechaces el resultado."))
        return filled, issues
    stored = {
        **filled,
        "interrupt_id": question.get("interrupt_id"),
        "seen": {"question": {"kind": kind, "question": str(question.get("question") or "")}},
    }
    return stored, issues


def _ticket_reject(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("id", "feedback"))
    ticket_id = data.get("id")
    feedback = data.get("feedback")
    if not isinstance(ticket_id, str) or not valid_id(ticket_id):
        issues.append(_invalid("id", "Ese id de ticket no es válido."))
    if not isinstance(feedback, str):
        issues.append(_invalid("feedback", "Tiene que ser texto."))
    elif not feedback.strip():
        issues.append(_required("feedback", "Contá qué hay que cambiar."))
    filled = {"id": ticket_id, "feedback": feedback}
    ticket = _ticket_of(context, ticket_id, issues)
    if ticket is None or issues:
        return filled, issues
    question = ticket.question if ticket.state == "needs_you" and isinstance(ticket.question, Mapping) else None
    if question is None:
        issues.append(_issue("id", "no_question", "El ticket no está esperando una respuesta."))
        return filled, issues
    if question.get("kind") != "approval":
        issues.append(_issue("id", "not_approval", "Este ticket no espera la aprobación de un resultado."))
        return filled, issues
    tree = (question.get("context") or {}).get("tree") if isinstance(question.get("context"), Mapping) else None
    interrupt_id = question.get("interrupt_id")
    if not isinstance(tree, str) or not isinstance(interrupt_id, str):
        issues.append(_issue("id", "no_question", "El ticket no espera un resultado para aprobar."))
        return filled, issues
    files = question.get("context", {}).get("files")
    count = len(files) if isinstance(files, list) else 0
    stored = {
        "id": ticket_id, "feedback": feedback, "interrupt_id": interrupt_id, "tree": tree,
        "seen": {"files": count},
    }
    return stored, []


def _branch_merge_create(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("target", "sources"))
    target = data.get("target")
    sources = data.get("sources")
    if not isinstance(target, str) or not target or "\0" in target:
        issues.append(_invalid("target", "La rama destino tiene que ser un nombre."))
        target = None
    if not isinstance(sources, list) or not all(isinstance(name, str) and name and "\0" not in name for name in sources):
        issues.append(_invalid("sources", "Las ramas origen tienen que ser una lista de nombres."))
        sources = None
    elif not 1 <= len(sources) <= 10:
        issues.append(_invalid("sources", "Se pueden mezclar de 1 a 10 ramas."))
        sources = None
    elif len(set(sources)) != len(sources):
        seen: set[str] = set()
        for name in sources:
            if name in seen:
                issues.append(_issue(name, "branch_duplicate", f"La rama '{name}' está repetida."))
            seen.add(name)
        sources = None
    elif target is not None and target in sources:
        issues.append(_issue(target, "branch_destination", "La rama destino no puede ser también origen."))
        sources = None
    if issues:
        return {}, issues
    project, project_issues = _project_doc(context)
    if project is None:
        return {}, project_issues
    listing, listing_issues = _branches(context, project, target)
    if listing is None:
        return {}, listing_issues
    rows = {row.get("name"): row for row in listing.get("branches") or ()}
    target_row = rows.get(shown(target))
    target_tip = listing.get("target")
    if target_tip is None:
        reason = (target_row or {}).get("target_reason") or "missing"
        issues.append(_branch_missing(target) if reason == "missing" else _branch_refused(target, str(reason)))
    elif not isinstance(target_tip.get("sha"), str):
        issues.append(_branch_missing(target))
    source_rows: list[tuple[str, Mapping[str, Any]]] = []
    for name in sources or ():
        if shown(name) != name:
            issues.append(_branch_refused(name, "encoding"))
            continue
        row = rows.get(name)
        if row is None:
            issues.append(_branch_missing(name))
            continue
        reason = row.get("source_reason")
        if reason is not None:
            issues.append(_branch_refused(name, str(reason)))
            continue
        if not isinstance(row.get("sha"), str):
            issues.append(_branch_refused(name, "not_commit"))
            continue
        source_rows.append((name, row))
    if issues:
        return {}, issues
    stored = {
        "target": {"name": target, "sha": str(target_tip["sha"])},
        "sources": [{"name": name, "sha": str(row["sha"])} for name, row in source_rows],
        "seen": {"sources": [
            {"name": name, "ahead": row.get("ahead"), "uncommitted": bool(row.get("dirty"))}
            for name, row in source_rows
        ]},
    }
    return stored, []


def _merge_ticket(kind: str, data: Mapping[str, Any], context: Context, *, branch: bool) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("ticket_id",))
    ticket_id = data.get("ticket_id")
    if not isinstance(ticket_id, str) or not valid_id(ticket_id):
        issues.append(_invalid("ticket_id", "Ese id de merge no es válido."))
        return {}, issues
    row = context.queue.get_branch_merge(ticket_id) if branch else context.queue.get_merge(ticket_id)
    if row is None or row.project_id != context.project_id:
        issues.append(_issue("ticket_id", "not_found", "Ese merge no es de este proyecto."))
        return {}, issues
    return {"ticket_id": ticket_id}, []


def _merge_prepare(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ())
    _project, project_issues = _project_doc(context)
    return {}, issues + project_issues


def _project_update(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("changes",))
    raw_changes = data.get("changes")
    if not isinstance(raw_changes, Mapping) or not raw_changes:
        issues.append(_invalid("changes", "Decí qué campos del proyecto cambian."))
        return {}, issues
    for field in raw_changes:
        if not isinstance(field, str) or field not in PROJECT_FIELDS:
            issues.append(_issue(
                f"changes.{field}", "repo" if field == "repo" else "project_field",
                "El repositorio no se puede cambiar." if field == "repo" else
                f"El campo '{field}' no se puede cambiar desde el chat.",
            ))
    if issues:
        return {}, issues
    try:
        current = context.projects.get(context.project_id)
    except NotFound:
        return {}, [_issue("$", "not_found", "El proyecto no existe.")]
    except Invalid as exc:
        return {}, list(exc.issues)
    current_doc = current.doc
    current_data = current_doc.model_dump(mode="json", by_alias=True)
    candidate_data = dict(current_data)
    for field, value in raw_changes.items():
        candidate_data[field] = value
    try:
        candidate = ProjectDoc.model_validate(candidate_data)
    except ValidationError as exc:
        mapped = [
            _issue(
                f"changes.{'.'.join(str(p) for p in error.get('loc', ()))}" if error.get("loc") else "changes",
                str(error.get("type", "invalid")), str(error.get("msg", "invalid")),
            )
            for error in exc.errors()
        ]
        return {}, mapped
    valid_issues = list(context.projects.validate(candidate, context.config))
    if any(issue.severity == "error" for issue in valid_issues):
        return {}, valid_issues
    if "target_branch" in raw_changes and candidate.target_branch is not None:
        listing, listing_issues = _branches(context, candidate, candidate.target_branch)
        if listing is None:
            return {}, listing_issues
        target_tip = listing.get("target")
        if target_tip is None or target_tip.get("name") != candidate.target_branch:
            rows = {row.get("name"): row for row in listing.get("branches") or ()}
            reason = (rows.get(shown(candidate.target_branch)) or {}).get("target_reason") or "missing"
            return {}, [
                _branch_missing(candidate.target_branch) if reason == "missing"
                else _branch_refused(candidate.target_branch, str(reason))
            ]
    dumped = candidate.model_dump(mode="json", by_alias=True)
    changes = [
        {"field": field, "from": current_data[field], "to": dumped[field]}
        for field in PROJECT_FIELDS if field in raw_changes
    ]
    lost: set[str] = set()
    agents = context.docs.effective_agents()
    for field in _PIPELINE_FIELDS:
        if field not in raw_changes or current_data[field] == dumped[field]:
            continue
        try:
            old_doc = context.docs.get_pipeline(current_data[field])[0]
            new_doc = context.docs.get_pipeline(dumped[field])[0]
        except (NotFound, Invalid):
            continue
        lost.update(bundle.lost_control_kinds(old_doc, new_doc, agents))
    order = ("approval", "review", "qa", "security")
    stored = {
        "changes": changes,
        "seen": {"lost": [kind for kind in order if kind in lost]},
    }
    return stored, []


def _project_pause(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("paused",))
    paused = data.get("paused")
    if not isinstance(paused, bool):
        issues.append(_invalid("paused", "Tiene que ser verdadero o falso."))
    if issues:
        return {}, issues
    _project, project_issues = _project_doc(context)
    if project_issues:
        return {}, project_issues
    return {"paused": paused}, []


def _project_remove(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ())
    _project, project_issues = _project_doc(context)
    return {}, issues + project_issues


def _chat_set_model(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("model",))
    model = data.get("model")
    if model is not None:
        if not isinstance(model, str) or "/" not in model or any(
            not part or any(ch.isspace() for ch in part) for part in model.split("/", 1)
        ):
            issues.append(_invalid("model", "El modelo tiene que ser proveedor/modelo."))
        elif model.split("/", 1)[0] not in context.config.providers:
            issues.append(_issue(
                "model", "unknown_provider", f"El proveedor '{model.split('/', 1)[0]}' no está configurado.",
            ))
    if issues:
        return {}, issues
    try:
        current = ChatStore(context.queue).thread_model(context.thread_id)
    except UnknownError:
        return {}, [_issue("$", "not_found", "La conversación no existe.")]
    return {"model": model, "from": current}, []


def _open(data: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    issues = _extra_keys(data, ("screen", "id"))
    screen = data.get("screen")
    if not isinstance(screen, str) or screen not in OPEN_SCREENS:
        issues.append(_issue("screen", "unknown_screen", "Esa pantalla no existe."))
        return {}, issues
    ident = data.get("id")
    if ident is not None:
        if not isinstance(ident, str) or not valid_id(ident):
            issues.append(_issue("id", "invalid_id", "Ese id no es válido."))
            ident = None
    if screen == "ticket":
        if ident is None:
            issues.append(_invalid("id", "Falta el ticket que hay que abrir."))
            return {}, issues
        ticket = _ticket_of(context, ident, issues)
        if ticket is None:
            return {}, issues
    elif screen in ("agents", "pipelines"):
        if ident is not None:
            if screen == "agents":
                found = ident in context.docs.effective_agents()
            else:
                try:
                    found = context.docs.get_pipeline(ident) is not None
                except (NotFound, Invalid):
                    found = False
            if not found:
                issues.append(_issue("id", "not_found", "Ese id no existe."))
                return {}, issues
    elif ident is not None:
        issues.append(_issue("id", "unexpected", "Esa pantalla no lleva id."))
        return {}, issues
    stored = {"screen": screen, **({} if ident is None else {"id": ident})}
    return stored, issues


def prepare(kind: str, raw: Mapping[str, Any], context: Context) -> tuple[dict[str, Any], list[Issue]]:
    """Validate a model proposal and add what the service pins and shows.

    Returns the params stored with the proposal and the issues that stop it. Never runs an action.
    """
    if not isinstance(kind, str) or kind not in PROPOSABLE:
        return {}, [_issue("kind", "not_proposable", "Eso no se puede proponer.")]
    if not isinstance(raw, Mapping):
        return {}, [_invalid("$", "La propuesta tiene que ser un objeto.")]
    data = _clean(raw)
    if kind == "ticket.create":
        return _ticket_create(data, context)
    if kind in ("ticket.change", "ticket.start", "ticket.cancel", "ticket.retry", "ticket.priority", "ticket.interrupt"):
        if kind == "ticket.change":
            data = {"now": False, **data}
        return _ticket_simple(kind, data, context)
    if kind == "ticket.answer":
        return _ticket_answer(data, context)
    if kind == "ticket.reject":
        return _ticket_reject(data, context)
    if kind == "branch_merge.create":
        return _branch_merge_create(data, context)
    if kind == "branch_merge.renew":
        return _merge_ticket(kind, data, context, branch=True)
    if kind == "branch_merge.discard":
        return _merge_ticket(kind, data, context, branch=True)
    if kind == "merge.prepare":
        return _merge_prepare(data, context)
    if kind == "merge.discard":
        return _merge_ticket(kind, data, context, branch=False)
    if kind == "project.update":
        return _project_update(data, context)
    if kind == "project.pause":
        return _project_pause(data, context)
    if kind == "project.remove":
        return _project_remove(data, context)
    if kind == "chat.set_model":
        return _chat_set_model(data, context)
    return _open(data, context)


# --- confirming ---------------------------------------------------------------

def edited_params(kind: str, stored: Mapping[str, Any], edits: Mapping[str, Any] | None) -> dict[str, Any]:
    """A copy of the stored params with the only editable field replaced, when the user sent one."""
    result = dict(stored)
    field = EDITABLE.get(kind)
    if isinstance(edits, Mapping) and field is not None and field in edits and isinstance(edits[field], str):
        result[field] = edits[field]
    return result


def _edit_issues(kind: str, stored: dict[str, Any], edits: Mapping[str, Any] | None) -> list[Issue]:
    field = EDITABLE.get(kind)
    if isinstance(edits, Mapping) and field is not None and field in edits:
        if not isinstance(edits[field], str):
            return [_invalid(field, "Tiene que ser texto.")]
    return []


def ready(
    kind: str, stored: Mapping[str, Any], edits: Mapping[str, Any] | None, context: Context,
) -> tuple[dict[str, Any], list[Issue]]:
    """Apply the user's edits, compare the pinned facts and return the API method's params.

    Raises Stale (project fields, model), ConflictError (questions, results) or MergeError (branches)
    when a pinned fact changed. Returns issues for values that do not validate.
    """
    if kind not in PROPOSABLE:
        return {}, [_issue("kind", "not_proposable", "Eso no se puede proponer.")]
    if kind == "open":
        return {}, [_issue("kind", "not_decidable", "Esta propuesta solo abre una pantalla.")]
    if not isinstance(stored, Mapping):
        return {}, [_invalid("$", "La propuesta guardada no se puede leer.")]
    edit_issues = _edit_issues(kind, dict(stored), edits)
    if edit_issues:
        return {}, edit_issues
    params = edited_params(kind, stored, edits)

    if kind == "ticket.create":
        filled = {key: value for key, value in params.items() if key not in ("project_id", "client_key")}
        return _ticket_create(filled, context)
    if kind in ("ticket.change", "ticket.start", "ticket.cancel", "ticket.retry", "ticket.priority", "ticket.interrupt"):
        data = {key: value for key, value in params.items()}
        if kind == "ticket.change":
            data = {"now": False, **data}
        return _ticket_simple(kind, data, context)
    if kind == "ticket.answer":
        issues: list[Issue] = []
        text = params.get("text")
        if not isinstance(text, str):
            issues.append(_invalid("text", "Tiene que ser texto."))
        elif not text.strip():
            issues.append(_required("text", "Escribí una respuesta."))
        elif text.strip().lower() == "abandon":
            issues.append(_issue("text", "abandon_word", "Para abandonar, usá la tarjeta de cancelar el ticket."))
        ticket_id = params.get("id")
        if not isinstance(ticket_id, str) or not valid_id(ticket_id):
            issues.append(_invalid("id"))
        if issues:
            return {}, issues
        ticket = context.queue.get(ticket_id)
        if ticket is None or ticket.project_id != context.project_id:
            # The ticket is gone: let the API method report NOT_FOUND.
            return {"id": ticket_id, "interrupt_id": params.get("interrupt_id"), "text": text}, []
        question = ticket.question if ticket.state == "needs_you" and isinstance(ticket.question, Mapping) else None
        if (
            question is None
            or question.get("kind") == "approval"
            or question.get("interrupt_id") != params.get("interrupt_id")
        ):
            raise ConflictError(f"ticket {ticket_id}: another question is pending")
        return {"id": ticket_id, "interrupt_id": params.get("interrupt_id"), "text": text}, []
    if kind == "ticket.reject":
        issues = []
        feedback = params.get("feedback")
        if not isinstance(feedback, str):
            issues.append(_invalid("feedback", "Tiene que ser texto."))
        elif not feedback.strip():
            issues.append(_required("feedback", "Contá qué hay que cambiar."))
        ticket_id = params.get("id")
        if not isinstance(ticket_id, str) or not valid_id(ticket_id):
            issues.append(_invalid("id"))
        if issues:
            return {}, issues
        ticket = context.queue.get(ticket_id)
        if ticket is None or ticket.project_id != context.project_id:
            return {
                "id": ticket_id, "interrupt_id": params.get("interrupt_id"),
                "tree": params.get("tree"), "feedback": feedback,
            }, []
        question = ticket.question if ticket.state == "needs_you" and isinstance(ticket.question, Mapping) else None
        tree = ((question or {}).get("context") or {}).get("tree") if isinstance(question, Mapping) else None
        if (
            question is None
            or question.get("kind") != "approval"
            or question.get("interrupt_id") != params.get("interrupt_id")
            or tree != params.get("tree")
        ):
            raise ConflictError(f"ticket {ticket_id}: the result waiting for approval changed")
        return {
            "id": ticket_id, "interrupt_id": params.get("interrupt_id"),
            "tree": params.get("tree"), "feedback": feedback,
        }, []
    if kind == "branch_merge.create":
        project, project_issues = _project_doc(context)
        if project is None:
            return {}, project_issues
        target = params.get("target")
        sources = params.get("sources")
        if not isinstance(target, Mapping) or not isinstance(sources, list):
            return {}, [_invalid("$", "La propuesta guardada no se puede leer.")]
        target_name = target.get("name")
        target_sha = target.get("sha")
        listing, listing_issues = _branches(context, project, target_name if isinstance(target_name, str) else None)
        if listing is None:
            return {}, listing_issues
        rows = {row.get("name"): row for row in listing.get("branches") or ()}
        target_tip = listing.get("target")
        moved: list[dict[str, str]] = []
        target_row = rows.get(shown(target_name)) if isinstance(target_name, str) else None
        if (
            target_tip is None or not isinstance(target_tip.get("sha"), str)
            or target_tip.get("name") != target_name
        ):
            reason = (target_row or {}).get("target_reason") or "missing"
            moved.append({"name": str(target_name), "reason": "missing" if reason == "missing" else str(reason)})
        elif target_tip.get("sha") != target_sha:
            moved.append({"name": str(target_name), "reason": "moved"})
        for source in sources:
            if not isinstance(source, Mapping):
                return {}, [_invalid("$", "La propuesta guardada no se puede leer.")]
            name, sha = source.get("name"), source.get("sha")
            row = rows.get(shown(name)) if isinstance(name, str) else None
            if row is None or not isinstance(row.get("sha"), str):
                moved.append({"name": str(name), "reason": "missing"})
            elif row.get("sha") != sha:
                moved.append({"name": str(name), "reason": "moved"})
        if moved:
            raise MergeError("branches", "some branches changed since the proposal was prepared", branches=moved)
        return {
            "project_id": context.project_id,
            "target": {"name": target_name, "sha": target_sha},
            "sources": [{"name": s.get("name"), "sha": s.get("sha")} for s in sources],
        }, []
    if kind in ("branch_merge.renew", "branch_merge.discard", "merge.discard"):
        ticket_id = params.get("ticket_id")
        if not isinstance(ticket_id, str) or not valid_id(ticket_id):
            return {}, [_invalid("ticket_id")]
        return {"ticket_id": ticket_id}, []
    if kind == "merge.prepare":
        return {"project_id": context.project_id}, []
    if kind == "project.update":
        changes = params.get("changes")
        if not isinstance(changes, list):
            return {}, [_invalid("changes", "La propuesta guardada no se puede leer.")]
        try:
            current = context.projects.get(context.project_id)
        except NotFound:
            return {}, [_issue("$", "not_found", "El proyecto no existe.")]
        except Invalid as exc:
            return {}, list(exc.issues)
        current_data = current.doc.model_dump(mode="json", by_alias=True)
        stale: list[str] = []
        updates: dict[str, Any] = {}
        for change in changes:
            if not isinstance(change, Mapping) or not isinstance(change.get("field"), str):
                return {}, [_invalid("changes", "La propuesta guardada no se puede leer.")]
            field = change["field"]
            if field not in PROJECT_FIELDS:
                return {}, [_issue("changes", "project_field", f"El campo '{field}' no se puede cambiar.")]
            if current_data.get(field) != change.get("from"):
                stale.append(field)
            updates[field] = change.get("to")
        if stale:
            raise Stale(stale)
        candidate_data = {**current_data, **updates}
        try:
            candidate = ProjectDoc.model_validate(candidate_data)
        except ValidationError as exc:
            return {}, _validation_issues(exc, "changes")
        issues = list(context.projects.validate(candidate, context.config))
        if issues:
            return {}, issues
        return {"doc": candidate.model_dump(mode="json", by_alias=True), "base_hash": current.hash}, []
    if kind == "project.pause":
        paused = params.get("paused")
        if not isinstance(paused, bool):
            return {}, [_invalid("paused", "Tiene que ser verdadero o falso.")]
        return {"id": context.project_id, "paused": paused}, []
    if kind == "project.remove":
        return {"id": context.project_id}, []
    if kind == "chat.set_model":
        model = params.get("model")
        if model is not None and not isinstance(model, str):
            return {}, [_invalid("model")]
        try:
            current = ChatStore(context.queue).thread_model(context.thread_id)
        except UnknownError:
            return {}, [_issue("$", "not_found", "La conversación no existe.")]
        if current != params.get("from"):
            raise Stale(["model"])
        return {"thread_id": context.thread_id, "model": model}, []
    return {}, [_issue("kind", "not_proposable", "Eso no se puede proponer.")]


# --- why a proposal was dropped -------------------------------------------------

_REASONS: dict[str, tuple[str, str]] = {
    "not_proposable": ("esa acción no se puede proponer", "that action cannot be proposed"),
    "not_found": ("el ticket o el merge no es de este proyecto", "it is not part of this project"),
    "invalid": ("los datos no son válidos", "the data is not valid"),
    "invalid_params": ("los datos no son válidos", "the data is not valid"),
    "required": ("falta un dato obligatorio", "a required value is missing"),
    "extra": ("la propuesta trae un dato que no corresponde", "the proposal has a field it cannot take"),
    "abandon_word": ("para abandonar hay que usar la tarjeta de cancelar", "to abandon use the cancel card"),
    "approval": ("el ticket espera aprobar o rechazar el resultado", "the ticket is waiting for approval"),
    "not_approval": ("el ticket no espera aprobar un resultado", "the ticket is not waiting for approval"),
    "no_question": ("el ticket no tiene una pregunta pendiente", "the ticket has no pending question"),
    "unknown_screen": ("esa pantalla no existe", "that screen does not exist"),
    "invalid_id": ("ese id no es válido", "that id is not valid"),
    "unexpected": ("esa pantalla no lleva id", "that screen takes no id"),
    "unknown_provider": ("ese proveedor no está configurado", "that provider is not configured"),
    "project_field": ("ese campo no se puede cambiar desde el chat", "that field cannot be changed from chat"),
    "repo": ("el repositorio no se puede cambiar", "the repository cannot be changed"),
    "branches_unavailable": ("no se pudieron leer las ramas", "the branches could not be read"),
}

_BRANCH_REASONS = {
    "missing": ("no existe", "does not exist"),
    "moved": ("cambió", "changed"),
    "duplicate": ("está repetida", "is repeated"),
    "destination": ("es la rama destino", "is the destination branch"),
    "contained": ("ya está incluida", "is already contained"),
    "unrelated": ("no tiene historia en común", "has no common history"),
    "filters": ("usa filtros no soportados", "uses unsupported filters"),
    "encoding": ("tiene un nombre que no se puede leer", "has a name that cannot be read"),
    "name": ("no es un nombre válido", "is not a valid name"),
    "symbolic": ("es un enlace simbólico", "is a symbolic ref"),
    "not_commit": ("no apunta a un commit", "does not point to a commit"),
    "integration": ("es la rama de integración", "is the integration branch"),
    "ticket": ("es la rama de un ticket", "is a ticket branch"),
}


def drop_reason(kind: str, issues: Sequence[Issue], lang: str = "es") -> str:
    """A short bilingual reason for a proposal that was dropped, for the note in the chat."""
    index = 1 if lang == "en" else 0
    for issue in issues:
        code = issue.code or ""
        if code.startswith("branch_"):
            reason = code[len("branch_"):]
            words = _BRANCH_REASONS.get(reason)
            if words is not None:
                return (
                    f"la rama `{issue.path}` {words[0]}" if index == 0
                    else f"branch `{issue.path}` {words[1]}"
                )
        if code in _REASONS:
            words = _REASONS[code]
            if code == "not_found" and kind.startswith("project."):
                return "el proyecto no existe" if index == 0 else "the project does not exist"
            return words[index]
    if issues and index == 0:
        return issues[0].message
    return "los datos no son válidos" if index == 0 else "the data is not valid"
