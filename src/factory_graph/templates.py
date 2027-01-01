"""Ticket templates: which fields each one has, and the Markdown every role reads."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .api.schema import Issue

MAX_TITLE = 200
MAX_TEXT = 20_000
MAX_ITEMS = 30
MAX_NOTES = 20


@dataclass(frozen=True)
class Field:
    key: str
    heading: str
    required: bool = False
    many: bool = False


_DESCRIPTION = Field("description", "Description", required=True)
_ACCEPTANCE = Field("acceptance", "Acceptance criteria", many=True)
_MOTIVATION = Field("motivation", "Motivation")
_CONTEXT = Field("context", "Context")

FIELDS: dict[str, tuple[Field, ...]] = {
    "feature": (_DESCRIPTION, _ACCEPTANCE, _MOTIVATION, _CONTEXT),
    "bug": (
        _DESCRIPTION,
        Field("actual", "Actual result", required=True),
        Field("expected", "Expected result", required=True),
        Field("steps", "Steps to reproduce"),
        _ACCEPTANCE,
        _CONTEXT,
    ),
    "refactor": (
        _DESCRIPTION,
        Field("target", "Code to change", required=True),
        Field("motivation", "Motivation", required=True),
        _ACCEPTANCE,
        _CONTEXT,
    ),
    "research": (
        _DESCRIPTION,
        Field("question", "Question to answer", required=True),
        Field("hypotheses", "Hypotheses", many=True),
        Field("scope", "Scope"),
        _MOTIVATION,
        _CONTEXT,
    ),
    "plan": (
        _DESCRIPTION,
        Field("must", "What it has to do", many=True),
        Field("stack", "Technology"),
        Field("scope", "What stays out"),
        _CONTEXT,
    ),
    "free": (Field("description", "Description"),),
}


def kind_of(template: str) -> str:
    return template if template in ("research", "plan") else "work"


def issue(path: str, code: str, message: str) -> Issue:
    return Issue(path=path, code=code, message=message, severity="error")


def _text_issues(path: str, value: Any, limit: int = MAX_TEXT) -> list[Issue]:
    if not isinstance(value, str):
        return [issue(path, "type", "Tiene que ser texto.")]
    if len(value) > limit:
        return [issue(path, "too_long", f"Es demasiado largo: entran {limit} caracteres.")]
    if "\0" in value:
        return [issue(path, "bad_text", "Tiene un carácter que no se puede guardar.")]
    return []


def validate(
    template: str, title: str, fields: Mapping[str, Any], *,
    assumptions: Sequence[str] = (), answers: Sequence[Mapping[str, str]] = (),
) -> list[Issue]:
    issues = _text_issues("title", title, MAX_TITLE)
    if not issues and not title.strip():
        issues.append(issue("title", "required", "Falta el título."))
    known = {field.key: field for field in FIELDS[template]}
    for key in fields:
        if key not in known:
            issues.append(issue(f"fields.{key}", "unknown", "Esta plantilla no tiene ese campo."))
    for field in known.values():
        path = f"fields.{field.key}"
        value = fields.get(field.key)
        if field.many and value is not None:
            if not isinstance(value, list):
                issues.append(issue(path, "type", "Tiene que ser una lista."))
                continue
            if len(value) > MAX_ITEMS:
                issues.append(issue(path, "too_long", f"Entran {MAX_ITEMS} ítems como mucho."))
            for index, item in enumerate(value[:MAX_ITEMS]):
                issues += _text_issues(f"{path}.{index}", item)
        elif value is not None:
            issues += _text_issues(path, value)
        if field.required and not present(value):
            issues.append(issue(path, "required", "Falta completar este campo."))
    for name, notes in (("assumptions", assumptions), ("answers", answers)):
        if len(notes) > MAX_NOTES:
            issues.append(issue(name, "too_long", f"Entran {MAX_NOTES} como mucho."))
    for index, note in enumerate(assumptions[:MAX_NOTES]):
        issues += _text_issues(f"assumptions.{index}", note)
    for index, answer in enumerate(answers[:MAX_NOTES]):
        for key in ("question", "answer"):
            issues += _text_issues(f"answers.{index}.{key}", answer[key])
    return issues


def present(value: Any) -> bool:
    if isinstance(value, list):
        return any(isinstance(item, str) and item.strip() for item in value)
    return isinstance(value, str) and bool(value.strip())


def _item(text: str) -> str:
    """One list item; its further lines stay inside it."""
    return "- " + text.strip().replace("\n", "\n  ")


def render(
    template: str, fields: Mapping[str, Any], answers: Sequence[Mapping[str, str]] = (),
) -> str:
    """The ticket's `details`. Headings are fixed; the user's words are not changed."""
    parts: list[str] = []
    for field in FIELDS[template]:
        value = fields.get(field.key)
        if not present(value):
            continue
        body = "\n".join(_item(v) for v in value if v.strip()) if field.many else value.strip()
        parts.append(f"## {field.heading}\n\n{body}")
    given = [a for a in answers if a["answer"].strip()]
    if given:
        body = "\n".join(_item(f"{a['question'].strip()}\nAnswer: {a['answer'].strip()}") for a in given)
        parts.append(f"## Decisions of the user\n\n{body}")
    return "\n\n".join(parts)
