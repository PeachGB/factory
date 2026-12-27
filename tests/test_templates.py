from __future__ import annotations

import pytest

from factory_graph import templates


def codes(template: str, title: str, fields: dict, **more) -> set[tuple[str, str]]:
    return {(i.path, i.code) for i in templates.validate(template, title, fields, **more)}


def test_required_unknown_and_wrong_fields_are_named() -> None:
    assert codes("bug", " ", {"actual": "  ", "expected": "x", "color": "red", "acceptance": "a"}) == {
        ("title", "required"), ("fields.description", "required"), ("fields.actual", "required"),
        ("fields.color", "unknown"), ("fields.acceptance", "type"),
    }
    assert codes("free", "Just a title", {}) == set()
    assert codes("feature", "T", {"description": "d", "acceptance": ["ok", 3]}) == {("fields.acceptance.1", "type")}


def test_limits() -> None:
    assert codes("free", "x" * 201, {}) == {("title", "too_long")}
    assert codes("free", "t", {"description": "a\0b"}) == {("fields.description", "bad_text")}
    many = {"description": "d", "acceptance": ["x"] * 31}
    assert codes("feature", "t", many) == {("fields.acceptance", "too_long")}
    assert ("assumptions", "too_long") in codes("free", "t", {}, assumptions=["a"] * 21)


@pytest.mark.parametrize("template", templates.FIELDS)
def test_every_field_is_rendered_in_order(template: str) -> None:
    fields = {f.key: [f"{f.key}-1", f"{f.key}-2"] if f.many else f"{f.key} text" for f in templates.FIELDS[template]}
    text = templates.render(template, fields)
    positions = [text.index(f"## {f.heading}\n") for f in templates.FIELDS[template]]
    assert positions == sorted(positions)
    assert all((f"- {f.key}-2" if f.many else f"{f.key} text") in text for f in templates.FIELDS[template])


def test_render_keeps_the_users_words_and_skips_what_is_empty() -> None:
    text = templates.render(
        "feature", {"description": "Exportar <b>CSV</b>\n\n    código", "acceptance": ["uno\ndos", " "], "context": ""},
        [{"question": "¿Separador?", "answer": "Punto y coma"}, {"question": "¿Otra?", "answer": " "}],
    )
    assert text == (
        "## Description\n\nExportar <b>CSV</b>\n\n    código\n\n"
        "## Acceptance criteria\n\n- uno\n  dos\n\n"
        "## Decisions of the user\n\n- ¿Separador?\n  Answer: Punto y coma"
    )
