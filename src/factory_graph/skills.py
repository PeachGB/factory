"""SKILL.md parsing and skill documents stored under skills/<id>/SKILL.md."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from . import docstore as docstore_module
from .api.schema import Issue, SkillGetResult, SkillRow

if TYPE_CHECKING:  # pragma: no cover - imports only for type checkers
    from .docstore import DocStore

ORIGIN_LOCAL = "local"
_FRONT_MATTER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _issue(path: str, code: str, message: str) -> Issue:
    return Issue(path=path, code=code, message=message, severity="error")


def parse_front_matter(text: str) -> tuple[str | None, str | None, list[Issue]]:
    """Parse the simple 'key: value' front matter of a SKILL.md file."""
    issues: list[Issue] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, None, [
            _issue(
                "front_matter",
                "S1",
                "El SKILL.md tiene que empezar con un bloque de front matter entre '---'.",
            )
        ]
    closing: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing = index
            break
    if closing is None:
        return None, None, [
            _issue(
                "front_matter",
                "S1",
                "Falta la línea '---' que cierra el front matter del SKILL.md.",
            )
        ]
    values: dict[str, str] = {}
    for index in range(1, closing):
        raw = lines[index]
        if not raw.strip():
            continue
        if raw[0].isspace() or ":" not in raw:
            issues.append(
                _issue(
                    f"front_matter[{index}]",
                    "S1",
                    "La línea del front matter no tiene la forma 'clave: valor'.",
                )
            )
            continue
        key, _, value = raw.partition(":")
        key = key.strip()
        if not key or _FRONT_MATTER_RE.fullmatch(key) is None:
            issues.append(
                _issue(
                    f"front_matter[{index}]",
                    "S1",
                    "La línea del front matter no tiene la forma 'clave: valor'.",
                )
            )
            continue
        values[key] = value.strip()
    name = values.get("name", "").strip()
    description = values.get("description", "").strip()
    if not name:
        issues.append(
            _issue("front_matter.name", "S1", "Falta la clave 'name' en el front matter.")
        )
    if not description:
        issues.append(
            _issue(
                "front_matter.description",
                "S1",
                "Falta la clave 'description' en el front matter.",
            )
        )
    if issues:
        return None, None, issues
    return name, description, []


def validate_skill(skill_id: str, text: str) -> list[Issue]:
    issues: list[Issue] = []
    if not docstore_module.valid_id(skill_id):
        issues.append(
            _issue("id", "S2", f"El id '{skill_id}' del skill no es válido.")
        )
    if len(text.encode("utf-8")) > docstore_module.SKILL_LIMIT:
        issues.append(
            _issue("text", "S3", "El skill supera el tamaño máximo de 64 KiB.")
        )
    name, description, front_issues = parse_front_matter(text)
    issues.extend(front_issues)
    return issues


class SkillStore:
    """Skill documents on top of a DocStore."""

    def __init__(self, store: "DocStore") -> None:
        self.store = store

    def _skill_data(
        self, skill_id: str,
    ) -> tuple[str, str, str, str, str] | None:
        stored = self.store.read_skill(skill_id)
        if not stored.exists or stored.text is None or stored.issues:
            return None
        issues = validate_skill(skill_id, stored.text)
        if issues:
            return None
        name, description, _ = parse_front_matter(stored.text)
        assert name is not None and description is not None
        return stored.text, name, description, docstore_module.skill_hash(stored.text), ORIGIN_LOCAL

    def list(self) -> list[SkillRow]:
        rows: list[SkillRow] = []
        for name in self.store._list_names(("skills",)):
            if not docstore_module.valid_id(name):
                continue
            data = self._skill_data(name)
            if data is None:
                continue
            _text, skill_name, description, digest, origin = data
            rows.append(
                SkillRow(
                    id=name,
                    name=skill_name,
                    description=description,
                    hash=digest,
                    origin=origin,
                )
            )
        return rows

    def get(self, skill_id: str) -> SkillGetResult:
        if not docstore_module.valid_id(skill_id):
            raise docstore_module.NotFound("skill", skill_id)
        stored = self.store.read_skill(skill_id)
        if not stored.exists:
            raise docstore_module.NotFound("skill", skill_id)
        if stored.text is None:
            raise docstore_module.Invalid(stored.issues)
        issues = validate_skill(skill_id, stored.text)
        if any(issue.severity == "error" for issue in issues):
            raise docstore_module.Invalid(issues)
        return SkillGetResult(
            id=skill_id,
            text=stored.text,
            hash=docstore_module.skill_hash(stored.text),
            origin=ORIGIN_LOCAL,
        )

    def save(self, skill_id: str, text: str) -> str:
        with self.store.locked():
            issues = validate_skill(skill_id, text)
            if any(issue.severity == "error" for issue in issues):
                raise docstore_module.Invalid(issues)
            skill_texts = self.texts()
            skill_texts[skill_id] = text
            agents = self.store.effective_agents()
            for agent_id, agent in agents.items():
                if skill_id not in agent.skills:
                    continue
                for issue in self.store._agent_issues(
                    agent, self.store.config(), skill_texts,
                ):
                    if issue.severity != "error":
                        continue
                    issues.append(
                        Issue(
                            path=f"agents.{agent_id}.{issue.path}",
                            code=issue.code,
                            message=issue.message,
                            node_id=issue.node_id,
                            severity="error",
                        )
                    )
            if any(issue.severity == "error" for issue in issues):
                raise docstore_module.Invalid(issues)
            self.store.write_skill_unlocked(skill_id, text)
            return docstore_module.skill_hash(text)

    def delete(self, skill_id: str) -> None:
        if not docstore_module.valid_id(skill_id):
            raise docstore_module.NotFound("skill", skill_id)
        with self.store.locked():
            stored = self.store.read_skill(skill_id)
            if not stored.exists:
                raise docstore_module.NotFound("skill", skill_id)
            users = [
                agent_id
                for agent_id, agent in self.store.effective_agents().items()
                if skill_id in agent.skills
            ]
            if users:
                raise docstore_module.InUse(users)
            self.store._delete_skill_unlocked(skill_id)

    def texts(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for name in self.store._list_names(("skills",)):
            if not docstore_module.valid_id(name):
                continue
            data = self._skill_data(name)
            if data is None:
                continue
            result[name] = data[0]
        return result
