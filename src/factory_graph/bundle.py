"""Export and import bundles of pipelines, agents and skills."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import agents as agents_module
from . import pipeline as pipeline_module
from .api.schema import (
    AgentDoc,
    AgentNode,
    ApprovalNode,
    Bundle,
    ChecksNode,
    ConditionNode,
    ImportAccess,
    ImportApprovalChange,
    ImportConditionChange,
    ImportControlLoss,
    ImportEscalationChange,
    ImportItem,
    ImportModel,
    ImportOptionalChange,
    ImportPreview,
    ImportPromptChange,
    ImportProvider,
    ImportSkillChange,
    Issue,
    PipelineDoc,
    PromptText,
    QuestionNode,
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


_CONTROL_ROLES = ("review", "qa", "security")


def _required_controls(
    doc: PipelineDoc, agents: dict[str, AgentDoc], *, optional: bool = False,
    starts: list[str] | None = None, mixed: bool = False,
) -> dict[str, str]:
    """Controls every path from checks to the terminal must cross, alone or as a set.

    With optional, optional review/qa/security nodes are included too because the lead
    can plan them and they then have to run. With starts, look from those node ids up to
    the terminal without going through checks again (one exit of a condition).
    """
    checks = starts or [node.id for node in doc.nodes if isinstance(node, ChecksNode)]
    terminal = pipeline_module._terminal_id(doc)
    if not checks or terminal is None:
        return {}
    adjacency = pipeline_module._adjacency(doc)
    if starts:
        # A rejection starts a new round at checks; look only at the rest of this one.
        rounds = {node.id for node in doc.nodes if isinstance(node, ChecksNode)}
        adjacency = {
            key: [target for target in value if target not in rounds]
            for key, value in adjacency.items()
        }
    controls: dict[str, tuple[str, str]] = {}
    for node in doc.nodes:
        if isinstance(node, ApprovalNode):
            control = "approval"
        elif isinstance(node, AgentNode) and (optional or not node.optional):
            agent = agents.get(node.agent)
            control = agent.role if agent is not None and agent.role in _CONTROL_ROLES else None
        else:
            control = None
        if control is None:
            continue
        blocked = node.group if isinstance(node, AgentNode) and node.group is not None else node.id
        controls[node.id] = (control, blocked)
    result: dict[str, str] = {}
    for node_id, (control, blocked) in controls.items():
        if all(
            terminal not in pipeline_module.reachable(adjacency, check, without={blocked})
            for check in checks
        ):
            result[node_id] = control
    by_kind: dict[str, dict[str, str]] = {}
    for node_id, (control, blocked) in controls.items():
        by_kind.setdefault(control, {})[node_id] = blocked
    for control, members in by_kind.items():
        if control in result.values():
            continue
        # No single node is required, but one of this kind always is.
        if all(
            terminal not in pipeline_module.reachable(adjacency, check, without=set(members.values()))
            for check in checks
        ):
            result.update({node_id: control for node_id in members})
    if not mixed:
        return result
    remaining = {
        node_id: blocked for node_id, (_control, blocked) in controls.items()
        if node_id not in result
    }
    if remaining and all(
        terminal not in pipeline_module.reachable(adjacency, check, without=set(remaining.values()))
        for check in checks
    ):
        result.update({node_id: controls[node_id][0] for node_id in remaining})
    return result


def _control_kinds(
    doc: PipelineDoc, agents: dict[str, AgentDoc], *, optional: bool = True,
) -> dict[str, str]:
    result: dict[str, str] = {}
    for node in doc.nodes:
        if isinstance(node, ApprovalNode):
            result[node.id] = "approval"
        elif isinstance(node, AgentNode) and (optional or not node.optional):
            agent = agents.get(node.agent)
            if agent is not None and agent.role in _CONTROL_ROLES:
                result[node.id] = agent.role
    return result


def lost_control_kinds(
    old_doc: PipelineDoc, new_doc: PipelineDoc, agents: dict[str, AgentDoc],
) -> list[str]:
    """The kinds of control (approval, review, qa, security) the old pipeline required and the new one does not."""
    before = set(_required_controls(old_doc, agents).values())
    after = set(_required_controls(new_doc, agents).values())
    return [kind for kind in ("approval", "review", "qa", "security") if kind in before and kind not in after]


def _lost_controls(
    pipeline: str, old_doc: PipelineDoc, new_doc: PipelineDoc,
    old_agents: dict[str, AgentDoc], new_agents: dict[str, AgentDoc],
) -> list[ImportControlLoss]:
    lost: dict[str, str] = {}
    old_exits = {(edge.from_, edge.on): edge.to for edge in old_doc.edges}
    new_exits = {(edge.from_, edge.on): edge.to for edge in new_doc.edges}
    for optional in (False, True):
        before = _required_controls(old_doc, old_agents, optional=optional)
        after = _required_controls(new_doc, new_agents, optional=optional)
        for node_id, control in before.items():
            if after.get(node_id) != control:
                lost[node_id] = control
        mixed_before = _required_controls(
            old_doc, old_agents, optional=optional, mixed=True,
        )
        mixed_after = _required_controls(
            new_doc, new_agents, optional=optional, mixed=True,
        )
        for node_id, control in mixed_before.items():
            if mixed_after.get(node_id) != control:
                lost.setdefault(node_id, control)
        # What each exit of a condition was sure to cross, up to the next checks.
        for node in old_doc.nodes:
            if not isinstance(node, ConditionNode):
                continue
            for on in ("yes", "no"):
                if (node.id, on) not in old_exits or (node.id, on) not in new_exits:
                    continue
                before_exit = _required_controls(
                    old_doc, old_agents, optional=optional,
                    starts=[old_exits[(node.id, on)]],
                )
                still_exit = _required_controls(
                    new_doc, new_agents, optional=optional,
                    starts=[new_exits[(node.id, on)]],
                )
                for node_id, control in before_exit.items():
                    if (
                        after.get(node_id) != control
                        and still_exit.get(node_id) != control
                    ):
                        lost.setdefault(node_id, control)
    # A changed condition can switch off a control that is not on every path.
    old_controls = _control_kinds(old_doc, old_agents)
    new_optional_required = _required_controls(new_doc, new_agents, optional=True)
    old_nodes = {node.id: node for node in old_doc.nodes}
    new_nodes = {node.id: node for node in new_doc.nodes}
    adjacency = pipeline_module._adjacency(old_doc)
    for node_id, old_node in old_nodes.items():
        new_node = new_nodes.get(node_id)
        if not isinstance(old_node, ConditionNode) or not isinstance(new_node, ConditionNode):
            continue
        if old_node.test == new_node.test:
            continue
        downstream = pipeline_module.reachable(adjacency, node_id)
        for control_id, control in old_controls.items():
            if control_id in downstream and control_id not in new_optional_required:
                lost.setdefault(control_id, control)
    return [
        ImportControlLoss(pipeline=pipeline, node=node_id, control=lost[node_id])
        for node_id in sorted(lost)
    ]


def _node_mandatory(doc: PipelineDoc, node_id: str) -> bool:
    entry = pipeline_module._entry_node(doc)
    terminal = pipeline_module._terminal_id(doc)
    if entry is None or terminal is None:
        return False
    return terminal not in pipeline_module.reachable(
        pipeline_module._adjacency(doc), entry.id, without={node_id},
    )


def _flow_changes(
    pipeline: str, old_doc: PipelineDoc | None, new_doc: PipelineDoc,
) -> list[ImportConditionChange]:
    old_nodes = {node.id: node for node in old_doc.nodes} if old_doc else {}
    new_nodes = {node.id: node for node in new_doc.nodes}
    old_exits = {(edge.from_, edge.on): edge.to for edge in old_doc.edges} if old_doc else {}
    new_exits = {(edge.from_, edge.on): edge.to for edge in new_doc.edges}
    changes: list[ImportConditionChange] = []
    for node_id in sorted(set(old_nodes) | set(new_nodes)):
        old = old_nodes.get(node_id)
        new = new_nodes.get(node_id)
        old_condition = old if isinstance(old, ConditionNode) else None
        new_condition = new if isinstance(new, ConditionNode) else None
        if old_condition is None and new_condition is None:
            continue
        if old_condition is not None and new_condition is None:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="condition", action="removed",
                from_=old_condition.test,
            ))
            continue
        if old_condition is None and new_condition is not None:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="condition", action="added",
                to=new_condition.test,
            ))
            continue
        assert old_condition is not None and new_condition is not None
        if old_condition.test != new_condition.test:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="condition", action="changed",
                from_=old_condition.test, to=new_condition.test,
            ))
        if (
            old_doc is not None
            and _node_mandatory(old_doc, node_id)
            and not _node_mandatory(new_doc, node_id)
        ):
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="condition", action="bypassed",
                from_=old_condition.test, to=new_condition.test,
            ))
        for exit_name in ("yes", "no"):
            old_target = old_exits.get((node_id, exit_name))
            new_target = new_exits.get((node_id, exit_name))
            if old_target is not None and new_target is not None and old_target != new_target:
                changes.append(ImportConditionChange(
                    pipeline=pipeline, node=node_id, kind="condition", action="rewired",
                    exit=exit_name, from_target=old_target, to_target=new_target,
                ))
    for node_id in sorted(set(old_nodes) | set(new_nodes)):
        old = old_nodes.get(node_id)
        new = new_nodes.get(node_id)
        old_question = old if isinstance(old, QuestionNode) else None
        new_question = new if isinstance(new, QuestionNode) else None
        if old_question is None and new_question is None:
            continue
        if old_question is not None and new_question is None:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="question", action="removed",
                from_=old_question.text,
            ))
            continue
        if old_question is None and new_question is not None:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="question", action="added",
                to=new_question.text,
            ))
            continue
        assert old_question is not None and new_question is not None
        if old_question.text != new_question.text:
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="question", action="changed",
                from_=old_question.text, to=new_question.text,
            ))
        if (
            old_doc is not None
            and _node_mandatory(old_doc, node_id)
            and not _node_mandatory(new_doc, node_id)
        ):
            changes.append(ImportConditionChange(
                pipeline=pipeline, node=node_id, kind="question", action="bypassed",
                from_=old_question.text, to=new_question.text,
            ))
    return changes


def _pipeline_meaning(doc: PipelineDoc, agents: dict[str, AgentDoc]) -> Any:
    """The flow of a pipeline, ignoring layout, names and agent non-flow settings."""
    nodes: list[Any] = []
    used: set[str] = set()
    for node in sorted(doc.nodes, key=lambda item: item.id):
        if isinstance(node, AgentNode):
            used.add(node.agent)
            nodes.append(("agent", node.id, node.agent, node.group, node.optional))
        elif isinstance(node, ApprovalNode):
            nodes.append(("approval", node.id))
        elif isinstance(node, QuestionNode):
            nodes.append(("question", node.id, node.text))
        elif isinstance(node, ConditionNode):
            test = node.test
            value = tuple(test.value) if isinstance(test.value, list) else test.value
            nodes.append(("condition", node.id, test.field, test.op, value))
        else:
            nodes.append((node.type, node.id))
    edges = sorted((edge.from_, edge.on, edge.to) for edge in doc.edges)
    agent_roles: list[Any] = []
    for agent_id in sorted(used):
        agent = agents.get(agent_id)
        agent_roles.append((agent_id, agent.role if agent is not None else None))
    return (
        doc.kind,
        doc.fixer,
        doc.limits.build_rounds,
        doc.limits.conflict_rounds,
        tuple(nodes),
        tuple(edges),
        tuple(agent_roles),
    )


def _route_changed(
    old_doc: PipelineDoc, old_agents: dict[str, AgentDoc],
    new_doc: PipelineDoc, new_agents: dict[str, AgentDoc],
) -> bool:
    """The single flow check behind route_changes; other lists do not affect it."""
    return _pipeline_meaning(old_doc, old_agents) != _pipeline_meaning(
        new_doc, new_agents,
    )


def _destination(provider: str, config: Any) -> str:
    cfg = config.providers.get(provider)
    base_url = getattr(cfg, "base_url", None) if cfg is not None else None
    return f"{provider} ({base_url})" if base_url else provider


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

        old_agents = store.effective_agents()
        candidate_agents = dict(old_agents)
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

        imported_skill_ids = {skill.id for skill in bundle.skills}
        affected_agents = sorted(
            agent_id for agent_id, agent in old_agents.items()
            if agent_id not in imported_agent_ids
            and any(skill_id in imported_skill_ids for skill_id in agent.skills)
        )
        for agent_id in affected_agents:
            for issue in store._agent_issues(old_agents[agent_id], config, all_skill_texts):
                issues.append(
                    Issue(
                        path=f"agents.{agent_id}.{issue.path}",
                        code=issue.code,
                        message=issue.message,
                        node_id=issue.node_id,
                        severity=issue.severity,
                    )
                )

        if any(issue.severity == "error" for issue in issues):
            raise Invalid(issues)

        # Preview changes.
        items: list[ImportItem] = []
        previous_pipelines: dict[str, PipelineDoc | None] = {}
        unreadable_pipelines: list[str] = []
        for doc in bundle.pipelines:
            stored = store.read_json("pipelines", doc.id, PipelineDoc)
            previous_doc = (
                stored.doc if stored.exists and isinstance(stored.doc, PipelineDoc) else None
            )
            previous_pipelines[doc.id] = previous_doc
            if stored.exists and previous_doc is None:
                unreadable_pipelines.append(doc.id)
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

        previous_agents = {agent.id: existing_agent(agent.id) for agent in bundle.agents}
        access: list[ImportAccess] = []
        models: list[ImportModel] = []
        for agent in bundle.agents:
            previous = previous_agents[agent.id]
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

        protected_roles = ("review", "qa", "security")
        approvals: list[ImportApprovalChange] = []
        optionals: list[ImportOptionalChange] = []
        lost_controls: list[ImportControlLoss] = []
        condition_changes: list[ImportConditionChange] = []
        for doc in bundle.pipelines:
            previous_doc = previous_pipelines.get(doc.id)
            condition_changes.extend(_flow_changes(doc.id, previous_doc, doc))
            old_nodes = {node.id: node for node in previous_doc.nodes} if previous_doc else {}
            old_approvals = {
                node_id for node_id, node in old_nodes.items()
                if getattr(node, "type", None) == "approval"
            }
            new_approvals = {
                node.id for node in doc.nodes
                if getattr(node, "type", None) == "approval"
            }
            for node_id in sorted(new_approvals - old_approvals):
                approvals.append(
                    ImportApprovalChange(pipeline=doc.id, node=node_id, action="added")
                )
            for node_id in sorted(old_approvals - new_approvals):
                approvals.append(
                    ImportApprovalChange(pipeline=doc.id, node=node_id, action="removed")
                )
            if previous_doc is None:
                continue
            lost_controls.extend(_lost_controls(
                doc.id, previous_doc, doc, old_agents, candidate_agents,
            ))
            new_nodes = {node.id: node for node in doc.nodes}
            for old in previous_doc.nodes:
                if getattr(old, "type", None) != "agent":
                    continue
                old_agent = old_agents.get(old.agent)
                old_role = old_agent.role if old_agent is not None else None
                if old_role not in protected_roles:
                    continue
                old_optional = bool(old.optional)
                replacement = new_nodes.get(old.id)
                if replacement is None or getattr(replacement, "type", None) != "agent":
                    if not old_optional:
                        optionals.append(
                            ImportOptionalChange(
                                pipeline=doc.id, node=old.id, agent=old.agent,
                                role=old_role, from_=old_optional, to=None,
                                action="removed",
                            )
                        )
                    continue
                new_optional = bool(replacement.optional)
                new_agent_doc = candidate_agents.get(replacement.agent)
                new_role = new_agent_doc.role if new_agent_doc is not None else None
                if (
                    old_optional == new_optional
                    and old_role == new_role
                    and old.agent == replacement.agent
                ):
                    continue
                role_changed = new_role != old_role or old.agent != replacement.agent
                optionals.append(
                    ImportOptionalChange(
                        pipeline=doc.id, node=old.id, agent=old.agent,
                        role=old_role, from_=old_optional, to=new_optional,
                        action="changed",
                        new_agent=replacement.agent if role_changed else None,
                        new_role=new_role if role_changed else None,
                    )
                )

        for pipeline_id, existing_doc in store._all_pipelines():
            if pipeline_id in seen_pipelines:
                continue
            lost_controls.extend(_lost_controls(
                pipeline_id, existing_doc, existing_doc, old_agents, candidate_agents,
            ))

        route_changes: list[str] = []
        for doc in bundle.pipelines:
            if doc.id in unreadable_pipelines:
                continue
            previous_doc = previous_pipelines.get(doc.id)
            if previous_doc is None:
                continue
            if _route_changed(
                previous_doc, old_agents, doc, candidate_agents,
            ):
                route_changes.append(doc.id)
        for pipeline_id, existing_doc in store._all_pipelines():
            if pipeline_id in seen_pipelines:
                continue
            if _route_changed(
                existing_doc, old_agents, existing_doc, candidate_agents,
            ):
                route_changes.append(pipeline_id)

        prompt_changes: list[ImportPromptChange] = []
        skill_changes: list[ImportSkillChange] = []
        escalations: list[ImportEscalationChange] = []
        for agent in bundle.agents:
            previous = previous_agents[agent.id]
            old_prompt = previous.prompt if previous is not None else None
            new_prompt = agent.prompt
            if old_prompt != new_prompt:
                if old_prompt is None:
                    action = "added"
                elif new_prompt is None:
                    action = "removed"
                else:
                    action = "changed"
                prompt_changes.append(
                    ImportPromptChange(
                        agent=agent.id, action=action, from_=old_prompt, to=new_prompt,
                    )
                )
            old_skills = list(previous.skills) if previous is not None else []
            new_skills = list(agent.skills)
            if old_skills != new_skills:
                skill_changes.append(
                    ImportSkillChange(
                        agent=agent.id, from_=old_skills, to=new_skills,
                    )
                )
            old_escalation = list(previous.escalation) if previous is not None else []
            new_escalation = list(agent.escalation)
            if old_escalation != new_escalation:
                escalations.append(
                    ImportEscalationChange(
                        agent=agent.id, from_=old_escalation, to=new_escalation,
                    )
                )

        provider_usage: dict[str, set[str]] = {}
        for agent in bundle.agents:
            for ref in (*agent.models, *agent.escalation):
                provider = str(ref).split("/", 1)[0]
                provider_usage.setdefault(provider, set()).add(agent.id)
        providers = [
            ImportProvider(
                provider=provider_id,
                base_url=getattr(config.providers.get(provider_id), "base_url", None),
                used_by=sorted(provider_usage[provider_id]),
            )
            for provider_id in sorted(provider_usage)
        ]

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
        provider_addresses = [
            {
                "id": provider_id,
                "kind": getattr(provider, "kind", None),
                "base_url": getattr(provider, "base_url", None),
            }
            for provider_id, provider in sorted(config.providers.items())
        ]
        preview_hash = hashlib.sha256(
            pipeline_module.canonical_json(
                {
                    "content": content,
                    "replacements": replacements,
                    "providers": provider_addresses,
                }
            ).encode("utf-8")
        ).hexdigest()
        preview = ImportPreview(
            preview_hash=preview_hash,
            items=items,
            access=access,
            approvals=approvals,
            optionals=optionals,
            lost_controls=lost_controls,
            condition_changes=condition_changes,
            route_changes=route_changes,
            unreadable_pipelines=unreadable_pipelines,
            prompt_changes=prompt_changes,
            skill_changes=skill_changes,
            models=models,
            escalations=escalations,
            providers=providers,
            affected_agents=affected_agents,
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
