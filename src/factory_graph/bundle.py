"""Export and import bundles of pipelines, agents and skills."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from . import agents as agents_module
from . import pipeline as pipeline_module
from .api.schema import (
    AgentDoc,
    Bundle,
    ImportAccess,
    ImportItem,
    ImportModel,
    ImportPreview,
    Issue,
    PipelineDoc,
    PromptText,
    SavedDoc,
    SkillText,
)
from .docstore import (
    DocStore,
    Conflict,
    Invalid,
    NotFound,
    _model_issues,
    JsonLoadError,
    atomic_write,
    document_hash,
    parse_json_text,
    raw_hash,
    skill_hash,
    valid_id,
)
from .skills import parse_front_matter, validate_skill


def _issue(path: str, code: str, message: str, *, severity: str = "error") -> Issue:
    return Issue(path=path, code=code, message=message, severity=severity)


def _destination(provider: str, config: Any) -> str:
    cfg = config.providers.get(provider)
    base_url = getattr(cfg, "base_url", None) if cfg is not None else None
    host: str | None = None
    if base_url:
        try:
            host = urlparse(base_url).hostname
        except ValueError:
            host = None
    return f"{provider} ({host})" if host else provider


def _snapshot(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise OSError(f"cannot snapshot {path}: not a regular file owned by us")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class BundleStore:
    """Exports and imports bundles on top of a DocStore."""

    def __init__(self, store: DocStore) -> None:
        self.store = store

    # --- export -----------------------------------------------------------

    def export(self, kind: str, id: str) -> tuple[str, str]:
        if kind not in ("pipeline", "agent"):
            raise ValueError("kind must be 'pipeline' or 'agent'")
        if not valid_id(id):
            raise NotFound(kind, id)
        store = self.store
        config = store.config()
        builtins = agents_module.builtin_agents(config)
        skill_texts = store.skills.texts()

        if kind == "pipeline":
            doc, _hash, _builtin, _issues = store.get_pipeline(id)
            used_ids: set[str] = set()
            for node in doc.nodes:
                if getattr(node, "type", None) == "agent":
                    agent_id = getattr(node, "agent", None)
                    if isinstance(agent_id, str):
                        used_ids.add(agent_id)
            effective = store.effective_agents()
            export_agents: list[AgentDoc] = []
            for agent_id in sorted(used_ids):
                agent = effective.get(agent_id)
                if agent is None:
                    continue
                stored = store.read_json("agents", agent_id, AgentDoc)
                if agent_id not in builtins or stored.exists:
                    export_agents.append(agent)
            pipeline_docs = [doc]
        else:
            doc, _hash, _builtin, _issues = store.get_agent(id)
            export_agents = [doc]
            pipeline_docs = []

        skill_ids: set[str] = set()
        for agent in export_agents:
            skill_ids.update(agent.skills)
        skills = [
            {"id": skill_id, "text": skill_texts[skill_id]}
            for skill_id in sorted(skill_ids)
            if skill_id in skill_texts
        ]
        payload: dict[str, Any] = {
            "factory_graph_bundle": 1,
            "pipelines": [
                item.model_dump(mode="json", by_alias=True)
                for item in pipeline_docs
            ],
            "agents": [
                item.model_dump(mode="json", by_alias=True)
                for item in export_agents
            ],
            "skills": skills,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        return f"{id}.json", text

    # --- preview ----------------------------------------------------------

    def preview(self, content: str) -> ImportPreview:
        with self.store.locked():
            preview, _bundle = self._preview_unlocked(content)
            return preview

    def _preview_unlocked(self, content: str) -> tuple[ImportPreview, Bundle]:
        store = self.store
        config = store.config()

        if not isinstance(content, str):
            raise Invalid([
                _issue("content", "B1", "El paquete tiene que ser texto JSON.")
            ])
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError:
            raise Invalid([
                _issue("content", "B1", "El paquete no es UTF-8 válido.")
            ]) from None
        if len(encoded) > 1_048_576:
            raise Invalid([
                _issue("content", "B1", "El paquete supera el tamaño máximo de 1 MiB.")
            ])
        try:
            data = parse_json_text(content)
        except JsonLoadError as exc:
            raise Invalid([_issue("content", "B1", str(exc))]) from None
        if not isinstance(data, dict):
            raise Invalid([
                _issue("content", "B1", "El paquete tiene que ser un objeto JSON.")
            ])
        try:
            bundle = Bundle.model_validate(data)
        except ValidationError as exc:
            raise Invalid(_model_issues(exc, "bundle")) from None

        issues: list[Issue] = []
        builtins = agents_module.builtin_agents(config)
        builtin_pipelines = DocStore.builtin_pipelines()

        # Skills first: front matter and limits.
        seen_skills: set[str] = set()
        skill_names: dict[str, str] = {}
        for index, skill in enumerate(bundle.skills):
            if skill.id in seen_skills:
                issues.append(
                    _issue(
                        f"skills[{index}].id", "B2",
                        f"El skill '{skill.id}' está repetido en el paquete.",
                    )
                )
            seen_skills.add(skill.id)
            skill_issues = validate_skill(skill.id, skill.text)
            for issue in skill_issues:
                issues.append(
                    Issue(
                        path=f"skills[{index}].{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity=issue.severity,
                    )
                )
            if not skill_issues:
                name, _description, _ = parse_front_matter(skill.text)
                skill_names[skill.id] = name or skill.id

        all_skill_texts = store.skills.texts()
        for skill in bundle.skills:
            all_skill_texts[skill.id] = skill.text

        # Agents: ids, built-in role, role/access/provider/skill/total limits.
        seen_agents: set[str] = set()
        for index, agent in enumerate(bundle.agents):
            if agent.id in seen_agents:
                issues.append(
                    _issue(
                        f"agents[{index}].id", "B2",
                        f"El agente '{agent.id}' está repetido en el paquete.",
                    )
                )
            seen_agents.add(agent.id)
            original = builtins.get(agent.id)
            if original is not None and original.role != agent.role:
                issues.append(
                    _issue(
                        f"agents[{index}].role", "B3",
                        f"El rol de un agente incorporado no se puede cambiar (es '{original.role}').",
                    )
                )
            for issue in store._agent_issues(agent, config, all_skill_texts):
                issues.append(
                    Issue(
                        path=f"agents[{index}].{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity=issue.severity,
                    )
                )

        # Pipelines: reserved ids, duplicates and validation with bundle agents.
        seen_pipelines: set[str] = set()
        for index, doc in enumerate(bundle.pipelines):
            if doc.id in seen_pipelines:
                issues.append(
                    _issue(
                        f"pipelines[{index}].id", "B2",
                        f"El pipeline '{doc.id}' está repetido en el paquete.",
                    )
                )
            seen_pipelines.add(doc.id)
            if doc.id in builtin_pipelines:
                issues.append(
                    _issue(
                        f"pipelines[{index}].id", "B3",
                        f"El id '{doc.id}' está reservado por un pipeline incorporado.",
                    )
                )

        candidate_agents = store.effective_agents()
        for agent in bundle.agents:
            candidate_agents[agent.id] = agent
        for index, doc in enumerate(bundle.pipelines):
            for issue in pipeline_module.validate(doc, candidate_agents):
                issues.append(
                    Issue(
                        path=f"pipelines[{index}].{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity=issue.severity,
                    )
                )
        imported_agent_ids = {agent.id for agent in bundle.agents}
        for pipeline_id, existing_doc in store._all_pipelines():
            if pipeline_id in seen_pipelines:
                continue
            if not any(
                store._pipeline_uses_agent(existing_doc, agent_id)
                for agent_id in imported_agent_ids
            ):
                continue
            for issue in pipeline_module.validate(existing_doc, candidate_agents):
                if issue.severity != "error":
                    continue
                issues.append(
                    Issue(
                        path=f"pipelines.{pipeline_id}.{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity="error",
                    )
                )

        if any(issue.severity == "error" for issue in issues):
            raise Invalid(issues)

        # Preview changes.
        items: list[ImportItem] = []
        for doc in bundle.pipelines:
            stored = store.read_json("pipelines", doc.id, PipelineDoc)
            items.append(
                ImportItem(
                    kind="pipeline",
                    id=doc.id,
                    action="replace" if stored.exists else "create",
                    name=doc.name,
                )
            )
        for agent in bundle.agents:
            stored = store.read_json("agents", agent.id, AgentDoc)
            exists = stored.exists or agent.id in builtins
            items.append(
                ImportItem(
                    kind="agent",
                    id=agent.id,
                    action="replace" if exists else "create",
                    name=agent.name,
                )
            )
        for skill in bundle.skills:
            stored_skill = store.read_skill(skill.id)
            items.append(
                ImportItem(
                    kind="skill",
                    id=skill.id,
                    action="replace" if stored_skill.exists else "create",
                    name=skill_names.get(skill.id, skill.id),
                )
            )

        def existing_agent(agent_id: str) -> AgentDoc | None:
            stored = store.read_json("agents", agent_id, AgentDoc)
            if stored.exists:
                return stored.doc if isinstance(stored.doc, AgentDoc) else None
            return builtins.get(agent_id)

        access: list[ImportAccess] = []
        models: list[ImportModel] = []
        for agent in bundle.agents:
            previous = existing_agent(agent.id)
            if previous is None or previous.access != agent.access:
                access.append(
                    ImportAccess(
                        agent=agent.id,
                        from_=previous.access if previous is not None else None,
                        to=agent.access,
                    )
                )
            old_providers = {
                str(ref).split("/", 1)[0]
                for ref in (
                    list(previous.models) + list(previous.escalation)
                    if previous is not None
                    else []
                )
            }
            destinations: list[str] = []
            seen_providers: set[str] = set()
            for ref in list(agent.models) + list(agent.escalation):
                provider = str(ref).split("/", 1)[0]
                if provider in old_providers or provider in seen_providers:
                    continue
                seen_providers.add(provider)
                destinations.append(_destination(provider, config))
            changed_models = (
                previous is None
                or list(previous.models) != list(agent.models)
                or list(previous.escalation) != list(agent.escalation)
            )
            if changed_models or destinations:
                models.append(
                    ImportModel(
                        agent=agent.id,
                        from_=list(previous.models) if previous is not None else [],
                        to=list(agent.models),
                        sends_code_to=destinations,
                    )
                )

        prompts = [
            PromptText(agent=agent.id, text=agent.prompt)
            for agent in bundle.agents
            if agent.prompt is not None
        ]
        preview_skills = [
            SkillText(id=skill.id, text=skill.text) for skill in bundle.skills
        ]

        replacements: dict[str, str] = {}
        for item in items:
            if item.action != "replace":
                continue
            if item.kind == "pipeline":
                stored = store.read_json("pipelines", item.id, PipelineDoc)
                digest = (
                    document_hash(stored.doc)
                    if isinstance(stored.doc, PipelineDoc)
                    else raw_hash(stored.raw)
                )
            elif item.kind == "agent":
                stored = store.read_json("agents", item.id, AgentDoc)
                if stored.exists:
                    digest = (
                        document_hash(stored.doc)
                        if isinstance(stored.doc, AgentDoc)
                        else raw_hash(stored.raw)
                    )
                else:
                    digest = document_hash(builtins[item.id])
            else:
                stored_skill = store.read_skill(item.id)
                digest = (
                    skill_hash(stored_skill.text)
                    if stored_skill.text is not None
                    else raw_hash(stored_skill.raw)
                )
            replacements[f"{item.kind}:{item.id}"] = digest
        preview_hash = hashlib.sha256(
            pipeline_module.canonical_json(
                {"content": content, "replacements": replacements}
            ).encode("utf-8")
        ).hexdigest()
        preview = ImportPreview(
            preview_hash=preview_hash,
            items=items,
            access=access,
            models=models,
            prompts=prompts,
            skills=preview_skills,
            commands=[],
            network=[],
            issues=issues,
        )
        return preview, bundle

    # --- apply ------------------------------------------------------------

    def apply(self, content: str, preview_hash: str) -> list[SavedDoc]:
        store = self.store
        with store.locked():
            preview, bundle = self._preview_unlocked(content)
            if preview.preview_hash != preview_hash:
                raise Conflict(preview.preview_hash)

            targets: list[Path] = []
            for skill in bundle.skills:
                targets.append(store.skill_path(skill.id))
            for agent in bundle.agents:
                targets.append(store.json_path("agents", agent.id))
            for doc in bundle.pipelines:
                targets.append(store.json_path("pipelines", doc.id))
            snapshots = [(path, _snapshot(path)) for path in targets]

            saved: list[SavedDoc] = []
            try:
                for skill in bundle.skills:
                    store.write_skill_unlocked(skill.id, skill.text)
                    saved.append(SavedDoc(kind="skill", id=skill.id))
                for agent in bundle.agents:
                    store.write_json_unlocked("agents", agent.id, agent)
                    saved.append(SavedDoc(kind="agent", id=agent.id))
                for doc in bundle.pipelines:
                    store.write_json_unlocked("pipelines", doc.id, doc)
                    saved.append(SavedDoc(kind="pipeline", id=doc.id))
            except Exception:
                for path, old in snapshots:
                    try:
                        if old is None:
                            try:
                                os.unlink(path)
                            except FileNotFoundError:
                                pass
                            except OSError:
                                pass
                            if path.name == "SKILL.md":
                                try:
                                    os.rmdir(path.parent)
                                except OSError:
                                    pass
                        else:
                            atomic_write(path, old)
                    except OSError:
                        pass
                raise
            return saved
