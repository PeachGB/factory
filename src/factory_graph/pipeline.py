"""Pipeline documents as data: validation, compilation and bundle hashing."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from . import config as config_module
from .agents import validate_agent
from .api.schema import (
    AgentDoc,
    AgentNode,
    ApprovalNode,
    ChecksNode,
    ConditionNode,
    GroupNode,
    IntegrateNode,
    Issue,
    MergeNode,
    PipelineDoc,
    PipelineLimits,
    PipelineNode,
    QuestionNode,
    ReportNode,
    SplitNode,
)

RESERVED_NODE_IDS = frozenset(
    {"prepare", "approval", "commit", "sync", "ask", "finish", "lead"}
)
_TEMPLATE_VALUES = frozenset({"free", "feature", "bug", "refactor", "research"})
_PRIORITY_VALUES = frozenset({"high", "normal", "low"})
_PLANNED_ROLES = frozenset(
    {"product", "architect", "design", "qa", "security", "release"}
)
_ROLE_OUTPUT_KIND = {
    role: output.value if hasattr(output, "value") else str(output)
    for role, output in config_module.ROLE_OUTPUT.items()
}
_ROLE_OUTPUT_KIND.setdefault("chat", "reply")
_ROLE_OUTPUT_KIND.setdefault("intake", "preflight")
_ROLE_OUTPUT_KIND.setdefault("splitter", "split")


# --- small graph helpers ----------------------------------------------------

def _adjacency(doc: PipelineDoc) -> dict[str, list[str]]:
    node_ids = {node.id for node in doc.nodes}
    adjacency: dict[str, list[str]] = {node.id: [] for node in doc.nodes}
    for edge in doc.edges:
        if edge.from_ in node_ids and edge.to in node_ids:
            adjacency[edge.from_].append(edge.to)
    return adjacency


def reachable(
    adjacency: Mapping[str, Iterable[str]],
    start: str,
    without: Collection[str] = (),
) -> set[str]:
    """All nodes reachable from start without passing through `without`."""
    blocked = set(without)
    if start in blocked or start not in adjacency:
        return set()
    seen = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        for nxt in adjacency.get(node, ()):
            if nxt in blocked or nxt in seen:
                continue
            seen.add(nxt)
            stack.append(nxt)
    return seen


def _find_cycle(
    adjacency: Mapping[str, Iterable[str]], without: Collection[str] = ()
) -> str | None:
    blocked = set(without)
    for start in adjacency:
        if start in blocked:
            continue
        for nxt in adjacency.get(start, ()):
            if nxt in blocked:
                continue
            if start in reachable(adjacency, nxt, without):
                return start
    return None


def _issue(
    path: str,
    code: str,
    message: str,
    *,
    node_id: str | None = None,
    severity: str = "error",
) -> Issue:
    return Issue(
        path=path,
        code=code,
        message=message,
        node_id=node_id,
        severity=severity,
    )


def _coerce_doc(
    doc: PipelineDoc | Mapping[str, Any],
) -> tuple[PipelineDoc | None, list[Issue]]:
    if isinstance(doc, PipelineDoc):
        return doc, []
    try:
        return PipelineDoc.model_validate(doc), []
    except ValidationError as exc:
        issues = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc", ())) or "doc"
            issues.append(
                _issue(location, "V1", "El documento no cumple el formato.")
            )
        return None, issues


def _node_map(doc: PipelineDoc) -> dict[str, PipelineNode]:
    return {node.id: node for node in doc.nodes}


def _is_group_member(node: PipelineNode) -> bool:
    return isinstance(node, AgentNode) and node.group is not None


def _entry_node(doc: PipelineDoc) -> PipelineNode | None:
    node_ids = {node.id for node in doc.nodes}
    incoming = {edge.to for edge in doc.edges if edge.to in node_ids}
    entries = [
        node
        for node in doc.nodes
        if node.id not in incoming and not _is_group_member(node)
    ]
    return entries[0] if len(entries) == 1 else None


def _terminal_id(doc: PipelineDoc) -> str | None:
    if doc.kind == "research":
        matches = [node.id for node in doc.nodes if isinstance(node, ReportNode)]
    elif doc.kind in ("subdivide", "plan"):
        matches = [node.id for node in doc.nodes if isinstance(node, SplitNode)]
    else:
        matches = [node.id for node in doc.nodes if isinstance(node, IntegrateNode)]
    return matches[0] if len(matches) == 1 else None


def _base_role(node: PipelineNode, agents: Mapping[str, AgentDoc]) -> str | None:
    if not isinstance(node, AgentNode):
        return None
    agent = agents.get(node.agent)
    return None if agent is None else agent.role


def _role_output(agent: AgentDoc) -> str:
    return _ROLE_OUTPUT_KIND.get(agent.role, "")


def _writers(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> set[str]:
    result: set[str] = set()
    for node in doc.nodes:
        if not isinstance(node, AgentNode):
            continue
        agent = agents.get(node.agent)
        if agent is not None and agent.access == "write":
            result.add(node.id)
    return result


def _expected_outcomes(
    node: PipelineNode, agents: Mapping[str, AgentDoc]
) -> tuple[str, ...] | None:
    if isinstance(node, AgentNode):
        agent = agents.get(node.agent)
        if agent is None:
            return None
        if _role_output(agent) == "verdict":
            return ("accept", "reject")
        return ("ok",)
    if isinstance(node, GroupNode):
        return ("accept", "reject")
    if isinstance(node, ChecksNode):
        return ("pass", "fail")
    if isinstance(node, ConditionNode):
        return ("yes", "no")
    if isinstance(node, QuestionNode):
        return ("answered",)
    if isinstance(node, ApprovalNode):
        return ("approved", "rejected")
    if isinstance(node, MergeNode):
        return ("clean", "conflict")
    if isinstance(node, IntegrateNode):
        return ("conflict",)
    if isinstance(node, ReportNode):
        return ()
    if isinstance(node, SplitNode):
        return ()
    return ()


# --- one function per validation rule --------------------------------------

def _v1(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    seen: set[str] = set()
    for index, node in enumerate(doc.nodes):
        if node.id in RESERVED_NODE_IDS:
            issues.append(
                _issue(
                    f"nodes[{index}].id",
                    "V1",
                    f"El id '{node.id}' está reservado.",
                    node_id=node.id,
                )
            )
        if node.id in seen:
            issues.append(
                _issue(
                    f"nodes[{index}].id",
                    "V1",
                    f"El id '{node.id}' está repetido.",
                    node_id=node.id,
                )
            )
        seen.add(node.id)
    return issues


def _plan_shape(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    """Agents that report, the one that writes the tickets, the user's approval, and the tickets go to the queue."""
    planners = [n.id for n in doc.nodes if _base_role(n, agents) == "splitter"]
    approvals = [n.id for n in doc.nodes if isinstance(n, ApprovalNode)]
    splits = [n.id for n in doc.nodes if isinstance(n, SplitNode)]
    others = [
        n.id for n in doc.nodes
        if not isinstance(n, (AgentNode, ApprovalNode, SplitNode)) or n.id in _writers(doc, agents)
        or isinstance(n, AgentNode) and (n.group or (a := agents.get(n.agent)) and _role_output(a) not in ("report", "split"))
    ]
    edges = {(e.from_, e.on): e.to for e in doc.edges}
    if others or doc.fixer is not None:
        return [_issue("nodes", "V2", "Un plan solo tiene agentes que leen, una aprobación y el nodo split.",
                       node_id=(others or [doc.fixer])[0])]
    if not (len(planners) == len(approvals) == len(splits) == 1):
        return [_issue("nodes", "V2", "Un plan tiene un solo planner, una sola aprobación y un solo nodo split.")]
    if (edges.get((planners[0], "ok")), edges.get((approvals[0], "approved")), edges.get((approvals[0], "rejected"))) != (
        approvals[0], splits[0], planners[0],
    ):
        return [_issue("nodes", "V2", "La lista de tickets tiene que pasar por la aprobación, que la acepta o la devuelve al planner.",
                       node_id=approvals[0])]
    return []


def _v2(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    node_ids = {node.id for node in doc.nodes}
    incoming = {edge.to for edge in doc.edges if edge.to in node_ids}
    entries = [
        node
        for node in doc.nodes
        if node.id not in incoming and not _is_group_member(node)
    ]
    entry = entries[0] if len(entries) == 1 else None
    if len(entries) != 1:
        issues.append(_issue("nodes", "V2", "Tiene que haber un solo nodo de entrada."))

    if doc.kind == "plan":
        return issues + _plan_shape(doc, agents)
    if doc.kind == "work":
        if entry is not None and not (
            isinstance(entry, AgentNode) and _base_role(entry, agents) == "lead"
        ):
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La entrada de una pipeline de trabajo tiene que ser el plan del lead.",
                    node_id=entry.id,
                )
            )
        leads = [
            node for node in doc.nodes if _base_role(node, agents) == "lead"
        ]
        if len(leads) != 1:
            culprit = (
                leads[1].id
                if len(leads) > 1
                else (leads[0].id if leads else (entry.id if entry else None))
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "Tiene que haber un solo nodo del lead.",
                    node_id=culprit,
                )
            )
    elif doc.kind == "merge" and entry is not None:
        if not isinstance(entry, MergeNode):
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La entrada de una pipeline de merge tiene que ser el nodo merge.",
                    node_id=entry.id,
                )
            )
    elif doc.kind == "subdivide":
        if entry is not None and not (
            isinstance(entry, AgentNode) and _base_role(entry, agents) == "splitter"
        ):
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La entrada de una pipeline de subdivisión tiene que ser el splitter.",
                    node_id=entry.id,
                )
            )
        agent_nodes = [node for node in doc.nodes if isinstance(node, AgentNode)]
        if len(agent_nodes) != 1:
            culprit = (
                agent_nodes[1].id
                if len(agent_nodes) > 1
                else (
                    agent_nodes[0].id
                    if agent_nodes
                    else (entry.id if entry else None)
                )
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "Tiene que haber un solo agente en una pipeline de subdivisión.",
                    node_id=culprit,
                )
            )

    if doc.kind != "work":
        issues += [
            _issue(
                "nodes",
                "V2",
                "El nodo del lead es solo para pipelines de trabajo.",
                node_id=node.id,
            )
            for node in doc.nodes
            if _base_role(node, agents) == "lead"
        ]
    if doc.kind == "research" and entry is not None:
        reporters = {
            node.id
            for node in doc.nodes
            if isinstance(node, AgentNode) and not node.optional
        }
        if _terminal_id(doc) in reachable(
            _adjacency(doc), entry.id, without=reporters
        ):
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La investigación no puede terminar sin pasar por un agente obligatorio.",
                )
            )

    merges = [node for node in doc.nodes if isinstance(node, MergeNode)]
    integrates = [node for node in doc.nodes if isinstance(node, IntegrateNode)]
    reports = [node for node in doc.nodes if isinstance(node, ReportNode)]

    if doc.kind == "work":
        if merges:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo merge es solo para pipelines de merge.",
                    node_id=merges[0].id,
                )
            )
        if reports:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo report es solo para pipelines de investigación.",
                    node_id=reports[0].id,
                )
            )
        if len(integrates) != 1:
            culprit = integrates[1].id if len(integrates) > 1 else (
                integrates[0].id if integrates else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "Tiene que haber un solo nodo integrate.",
                    node_id=culprit,
                )
            )
        elif integrates[0].id != "integrate":
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo terminal tiene que llamarse integrate.",
                    node_id=integrates[0].id,
                )
            )
    elif doc.kind == "merge":
        if len(merges) != 1:
            culprit = merges[1].id if len(merges) > 1 else (
                merges[0].id if merges else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La pipeline de merge tiene que tener un solo nodo merge.",
                    node_id=culprit,
                )
            )
        elif entry is not None and merges[0].id != entry.id:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo merge tiene que ser la entrada.",
                    node_id=merges[0].id,
                )
            )
        if reports:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo report es solo para pipelines de investigación.",
                    node_id=reports[0].id,
                )
            )
        if len(integrates) != 1:
            culprit = integrates[1].id if len(integrates) > 1 else (
                integrates[0].id if integrates else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "Tiene que haber un solo nodo integrate.",
                    node_id=culprit,
                )
            )
        elif integrates[0].id != "integrate":
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo terminal tiene que llamarse integrate.",
                    node_id=integrates[0].id,
                )
            )
    elif doc.kind == "research":
        if merges:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "El nodo merge es solo para pipelines de merge.",
                    node_id=merges[0].id,
                )
            )
        if integrates:
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La investigación no usa el nodo integrate.",
                    node_id=integrates[0].id,
                )
            )
        if len(reports) != 1:
            culprit = reports[1].id if len(reports) > 1 else (
                reports[0].id if reports else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La investigación tiene que terminar en un solo nodo report.",
                    node_id=culprit,
                )
            )
    else:
        splits = [node for node in doc.nodes if isinstance(node, SplitNode)]
        if len(splits) != 1:
            culprit = splits[1].id if len(splits) > 1 else (
                splits[0].id if splits else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V2",
                    "La subdivisión tiene que terminar en un solo nodo split.",
                    node_id=culprit,
                )
            )
        for node in doc.nodes:
            if isinstance(node, ApprovalNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "La subdivisión no puede tener nodos de aprobación.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, QuestionNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "La subdivisión no puede hacer preguntas.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, MergeNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "El nodo merge es solo para pipelines de merge.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, IntegrateNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "La subdivisión no usa el nodo integrate.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, ReportNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "El nodo report es solo para pipelines de investigación.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, ConditionNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "La subdivisión no puede tener condiciones.",
                        node_id=node.id,
                    )
                )
            elif isinstance(node, GroupNode):
                issues.append(
                    _issue(
                        "nodes",
                        "V2",
                        "La subdivisión no puede tener grupos.",
                        node_id=node.id,
                    )
                )
    return issues


def _v3(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    node_ids = {node.id for node in doc.nodes}
    for index, edge in enumerate(doc.edges):
        if edge.from_ not in node_ids:
            issues.append(
                _issue(
                    f"edges[{index}].from",
                    "V3",
                    "La arista sale de un nodo que no existe.",
                )
            )
        if edge.to not in node_ids:
            issues.append(
                _issue(
                    f"edges[{index}].to",
                    "V3",
                    "La arista apunta a un nodo que no existe.",
                )
            )

    by_source: dict[str, list[tuple[int, Any]]] = {}
    for index, edge in enumerate(doc.edges):
        if edge.from_ in node_ids:
            by_source.setdefault(edge.from_, []).append((index, edge))

    for node_index, node in enumerate(doc.nodes):
        if _is_group_member(node):
            continue
        expected = _expected_outcomes(node, agents)
        if expected is None:
            continue
        seen_on: set[str] = set()
        for edge_index, edge in by_source.get(node.id, ()):
            if edge.on in seen_on:
                issues.append(
                    _issue(
                        f"edges[{edge_index}]",
                        "V3",
                        f"La salida '{edge.on}' está repetida.",
                        node_id=node.id,
                    )
                )
            seen_on.add(edge.on)
            if edge.on not in expected:
                issues.append(
                    _issue(
                        f"edges[{edge_index}].on",
                        "V3",
                        f"La salida '{edge.on}' no corresponde a este nodo.",
                        node_id=node.id,
                    )
                )
        for outcome in expected:
            if outcome not in seen_on:
                issues.append(
                    _issue(
                        f"nodes[{node_index}]",
                        "V3",
                        f"Falta la salida '{outcome}'.",
                        node_id=node.id,
                    )
                )

    members = {
        node.id
        for node in doc.nodes
        if isinstance(node, AgentNode) and node.group is not None
    }
    for index, edge in enumerate(doc.edges):
        if edge.from_ in members:
            issues.append(
                _issue(
                    f"edges[{index}].from",
                    "V3",
                    "Un miembro de grupo no puede tener aristas.",
                    node_id=edge.from_,
                )
            )
        if edge.to in members:
            issues.append(
                _issue(
                    f"edges[{index}].to",
                    "V3",
                    "No se puede apuntar a un miembro de grupo.",
                    node_id=edge.to,
                )
            )

    entry = _entry_node(doc)
    terminal = _terminal_id(doc)
    if entry is not None:
        adjacency = _adjacency(doc)
        reached = reachable(adjacency, entry.id)
        for node in doc.nodes:
            if _is_group_member(node) and node.group in reached:
                reached.add(node.id)
            if node.id not in reached:
                issues.append(
                    _issue(
                        "nodes",
                        "V3",
                        "El nodo no se alcanza desde la entrada.",
                        node_id=node.id,
                    )
                )
        if terminal is not None:
            for node in doc.nodes:
                if _is_group_member(node):
                    continue
                if terminal not in reachable(adjacency, node.id):
                    issues.append(
                        _issue(
                            "nodes",
                            "V3",
                            "Desde este nodo no se llega a la terminal.",
                            node_id=node.id,
                        )
                    )
    return issues


def _v4(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    if doc.kind == "plan":
        return issues           # _plan_shape
    writers = _writers(doc, agents)
    checks = [
        node for node in doc.nodes if isinstance(node, ChecksNode)
    ]
    if doc.kind in ("work", "merge"):
        if len(checks) != 1:
            culprit = checks[1].id if len(checks) > 1 else (
                checks[0].id if checks else None
            )
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "Tiene que haber exactamente un nodo de checks.",
                    node_id=culprit,
                )
            )
        if doc.fixer is None:
            issues.append(_issue("fixer", "V4", "Falta el agente que arregla."))
        else:
            fixer_node = next(
                (node for node in doc.nodes if node.id == doc.fixer), None
            )
            if not isinstance(fixer_node, AgentNode) or doc.fixer not in writers:
                issues.append(
                    _issue(
                        "fixer",
                        "V4",
                        "El fixer tiene que ser un agente que escribe.",
                        node_id=fixer_node.id if fixer_node is not None else None,
                    )
                )
            elif fixer_node.optional:
                issues.append(
                    _issue(
                        "fixer",
                        "V4",
                        "El fixer no puede ser opcional.",
                        node_id=fixer_node.id,
                    )
                )
    elif doc.kind == "research":
        for node in doc.nodes:
            if isinstance(node, AgentNode) and node.id in writers:
                issues.append(
                    _issue(
                        "nodes",
                        "V4",
                        "La investigación no puede tener agentes que escriban.",
                        node_id=node.id,
                    )
                )
        if checks:
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "La investigación no puede tener checks.",
                    node_id=checks[0].id,
                )
            )
        if doc.fixer is not None:
            issues.append(
                _issue(
                    "fixer",
                    "V4",
                    "La investigación no tiene fixer.",
                    node_id=doc.fixer,
                )
            )
        cycle_node = _find_cycle(_adjacency(doc))
        if cycle_node is not None:
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "La investigación no puede tener ciclos.",
                    node_id=cycle_node,
                )
            )
    else:
        for node in doc.nodes:
            if isinstance(node, AgentNode) and node.id in writers:
                issues.append(
                    _issue(
                        "nodes",
                        "V4",
                        "La subdivisión no puede tener agentes que escriban.",
                        node_id=node.id,
                    )
                )
        if checks:
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "La subdivisión no puede tener checks.",
                    node_id=checks[0].id,
                )
            )
        if doc.fixer is not None:
            issues.append(
                _issue(
                    "fixer",
                    "V4",
                    "La subdivisión no tiene fixer.",
                    node_id=doc.fixer,
                )
            )

    for node in doc.nodes:
        if not isinstance(node, AgentNode) or node.id not in writers:
            continue
        if node.optional:
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "Un nodo que escribe no puede ser opcional.",
                    node_id=node.id,
                )
            )
        if node.group is not None:
            issues.append(
                _issue(
                    "nodes",
                    "V4",
                    "Un nodo que escribe no puede estar en un grupo.",
                    node_id=node.id,
                )
            )
    return issues


def _v5(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    # Research has no writers and its acyclicity is checked by V4; subdivide has no writers.
    if doc.kind in ("research", "subdivide", "plan"):
        return []
    writers = _writers(doc, agents)
    cycle_node = _find_cycle(_adjacency(doc), without=writers)
    if cycle_node is None:
        return []
    return [
        _issue(
            "nodes",
            "V5",
            "Hay un ciclo que no pasa por un nodo que escribe.",
            node_id=cycle_node,
        )
    ]


def _v6(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    if doc.kind not in ("work", "merge"):
        return []
    checks = [node.id for node in doc.nodes if isinstance(node, ChecksNode)]
    if not checks:
        return []
    forbidden_nodes: list[str] = []
    for node in doc.nodes:
        if isinstance(node, (ApprovalNode, GroupNode, IntegrateNode)):
            forbidden_nodes.append(node.id)
        elif isinstance(node, AgentNode) and not _is_group_member(node):
            agent = agents.get(node.agent)
            if agent is not None and _role_output(agent) == "verdict":
                forbidden_nodes.append(node.id)
    forbidden = set(forbidden_nodes)
    adjacency = _adjacency(doc)
    sources: list[str] = []
    entry = _entry_node(doc)
    if entry is not None:
        sources.append(entry.id)
    writers = _writers(doc, agents)
    sources.extend(node.id for node in doc.nodes if node.id in writers)

    issues: list[Issue] = []
    flagged: set[str] = set()
    for source in sources:
        hits = reachable(adjacency, source, without=checks)
        for hit in forbidden_nodes:
            if hit in hits and hit not in flagged:
                flagged.add(hit)
                issues.append(
                    _issue(
                        "nodes",
                        "V6",
                        "Se puede llegar acá sin pasar por checks.",
                        node_id=hit,
                    )
                )
    return issues


def _v7(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    if doc.kind in ("research", "subdivide", "plan"):
        return []
    checks = [node.id for node in doc.nodes if isinstance(node, ChecksNode)]
    terminal = _terminal_id(doc)
    if not checks or terminal is None:
        return []
    review_nodes: set[str] = set()
    review_groups: set[str] = set()
    for node in doc.nodes:
        if not isinstance(node, AgentNode) or node.optional:
            continue
        if _base_role(node, agents) != "review":
            continue
        review_nodes.add(node.id)
        if node.group is not None:
            review_groups.add(node.group)
    removed = review_nodes | review_groups
    adjacency = _adjacency(doc)
    if any(
        terminal in reachable(adjacency, checks_id, without=removed)
        for checks_id in checks
    ):
        return [
            _issue(
                "nodes",
                "V7",
                "Falta una revisión en el camino a la terminal.",
            )
        ]
    return []


def _v8(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    if doc.kind in ("subdivide", "plan"):
        return []
    terminal = _terminal_id(doc)
    if terminal is None:
        return []
    node_ids = {node.id for node in doc.nodes}
    writers = _writers(doc, agents)
    adjacency = _adjacency(doc)
    issues: list[Issue] = []
    for index, edge in enumerate(doc.edges):
        if edge.on not in ("reject", "rejected", "fail", "conflict"):
            continue
        if edge.from_ not in node_ids or edge.to not in node_ids:
            continue
        if terminal in reachable(adjacency, edge.to, without=writers):
            issues.append(
                _issue(
                    f"edges[{index}]",
                    "V8",
                    f"La salida '{edge.on}' llega a la terminal sin volver a escribir.",
                    node_id=edge.to,
                )
            )
    return issues


def _v9(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    if doc.kind in ("subdivide", "plan"):
        return []
    issues: list[Issue] = []
    groups: dict[str, list[tuple[int, AgentNode]]] = {
        node.id: [] for node in doc.nodes if isinstance(node, GroupNode)
    }
    for index, node in enumerate(doc.nodes):
        if not isinstance(node, AgentNode) or node.group is None:
            continue
        if node.group not in groups:
            issues.append(
                _issue(
                    f"nodes[{index}].group",
                    "V9",
                    "El grupo indicado no existe.",
                    node_id=node.id,
                )
            )
            continue
        groups[node.group].append((index, node))

    for group_node in (node for node in doc.nodes if isinstance(node, GroupNode)):
        members = groups[group_node.id]
        if not 2 <= len(members) <= 6:
            issues.append(
                _issue(
                    "nodes",
                    "V9",
                    "Un grupo tiene que tener entre 2 y 6 integrantes.",
                    node_id=group_node.id,
                )
            )
        verdicts = 0
        for index, member in members:
            agent = agents.get(member.agent)
            if agent is None:
                continue
            if agent.access not in ("read", "verify"):
                issues.append(
                    _issue(
                        f"nodes[{index}]",
                        "V9",
                        "Los integrantes del grupo solo pueden leer o verificar.",
                        node_id=member.id,
                    )
                )
            output = _role_output(agent)
            if output not in ("verdict", "report"):
                issues.append(
                    _issue(
                        f"nodes[{index}]",
                        "V9",
                        "Los integrantes del grupo tienen que emitir veredicto o reporte.",
                        node_id=member.id,
                    )
                )
            if output == "verdict":
                verdicts += 1
        if verdicts == 0:
            issues.append(
                _issue(
                    "nodes",
                    "V9",
                    "El grupo tiene que tener al menos un veredicto.",
                    node_id=group_node.id,
                )
            )
    return issues


def _v10(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    for index, node in enumerate(doc.nodes):
        if not isinstance(node, AgentNode):
            continue
        agent = agents.get(node.agent)
        if agent is None:
            issues.append(
                _issue(
                    f"nodes[{index}].agent",
                    "V10",
                    f"El agente '{node.agent}' no existe.",
                    node_id=node.id,
                )
            )
            continue
        if agent.role in ("chat", "intake"):
            issues.append(
                _issue(
                    f"nodes[{index}].agent",
                    "V10",
                    f"El agente '{agent.id}' no se puede usar en una pipeline.",
                    node_id=node.id,
                )
            )
        for agent_issue in validate_agent(agent):
            if agent_issue.severity != "error":
                continue
            issues.append(
                _issue(
                    f"nodes[{index}].agent.{agent_issue.path}",
                    "V10",
                    agent_issue.message,
                    node_id=node.id,
                )
            )
        if agent.access == "write" and _role_output(agent) == "verdict":
            issues.append(
                _issue(
                    f"nodes[{index}].agent",
                    "V10",
                    "Un agente que escribe no puede dar veredicto.",
                    node_id=node.id,
                )
            )
    return issues


def _available_after_checks(
    node_id: str,
    doc: PipelineDoc,
    checks: Sequence[str],
    adjacency: Mapping[str, Iterable[str]],
) -> bool:
    if doc.kind == "research" or not checks:
        return False
    entry = _entry_node(doc)
    if entry is None:
        return False
    return node_id not in reachable(adjacency, entry.id, without=checks)


def _v11(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    limits = doc.limits
    if not 1 <= int(limits.build_rounds) <= 10:
        issues.append(
            _issue(
                "limits.build_rounds",
                "V11",
                "Las rondas de build tienen que estar entre 1 y 10.",
            )
        )
    if not 0 <= int(limits.conflict_rounds) <= 5:
        issues.append(
            _issue(
                "limits.conflict_rounds",
                "V11",
                "Las rondas de conflicto tienen que estar entre 0 y 5.",
            )
        )

    adjacency = _adjacency(doc)
    checks = [node.id for node in doc.nodes if isinstance(node, ChecksNode)]
    for index, node in enumerate(doc.nodes):
        if not isinstance(node, ConditionNode):
            continue
        test = node.test
        field_name = test.field
        op = test.op
        value = test.value
        path = f"nodes[{index}].test"

        def bad(message: str) -> None:
            issues.append(
                _issue(path, "V11", message, node_id=node.id)
            )

        if field_name in ("template", "priority", "planned"):
            allowed = {
                "template": _TEMPLATE_VALUES,
                "priority": _PRIORITY_VALUES,
                "planned": _PLANNED_ROLES,
            }[field_name]
            if op != "in":
                bad(f"El campo {field_name} solo se prueba con 'in'.")
            elif not (
                isinstance(value, list)
                and all(isinstance(item, str) and item in allowed for item in value)
            ):
                bad(f"Los valores de {field_name} no son válidos.")
            if field_name == "planned" and doc.kind == "research":
                bad("La investigación no tiene plan para consultar 'planned'.")
        elif field_name == "round":
            if op != "gt" or not isinstance(value, int) or isinstance(value, bool):
                bad("El campo round solo se prueba con 'gt' y un entero.")
        elif field_name == "changed_files":
            if op != "any_glob" or not (
                isinstance(value, list)
                and all(isinstance(item, str) for item in value)
            ):
                bad("changed_files solo se prueba con 'any_glob' y una lista.")
            if not _available_after_checks(node.id, doc, checks, adjacency):
                bad("changed_files no está disponible antes de checks.")
        elif field_name == "diff_chars":
            if op != "gt" or not isinstance(value, int) or isinstance(value, bool):
                bad("diff_chars solo se prueba con 'gt' y un entero.")
            if not _available_after_checks(node.id, doc, checks, adjacency):
                bad("diff_chars no está disponible antes de checks.")
        else:
            bad("El campo de la condición no existe.")
    return issues


def _warnings(doc: PipelineDoc, agents: Mapping[str, AgentDoc]) -> list[Issue]:
    issues: list[Issue] = []
    used: set[str] = set()
    warned_single: set[str] = set()
    for node in doc.nodes:
        if not isinstance(node, AgentNode):
            continue
        used.add(node.agent)
        agent = agents.get(node.agent)
        if agent is None:
            continue
        if len(agent.models) == 1 and agent.id not in warned_single:
            warned_single.add(agent.id)
            issues.append(
                _issue(
                    f"agents.{agent.id}.models",
                    "W1",
                    f"El agente {agent.name} tiene un solo modelo, sin respaldo.",
                    severity="warning",
                )
            )
    has_verifier = any(
        isinstance(node, AgentNode)
        and (agent := agents.get(node.agent)) is not None
        and agent.role in ("qa", "security")
        for node in doc.nodes
    )
    if not has_verifier and doc.kind != "plan":
        issues.append(
            _issue(
                "nodes",
                "W2",
                "No hay nodos de QA ni de seguridad.",
                severity="warning",
            )
        )
    for agent_id in agents:
        if agent_id not in used:
            issues.append(
                _issue(
                    f"agents.{agent_id}",
                    "W3",
                    f"El agente '{agent_id}' no se usa en esta pipeline.",
                    severity="warning",
                )
            )
    return issues


# --- public API -------------------------------------------------------------

def validate(
    doc: PipelineDoc | Mapping[str, Any],
    agents: Mapping[str, AgentDoc],
) -> list[Issue]:
    parsed, parse_issues = _coerce_doc(doc)
    if parsed is None:
        return parse_issues
    issues = _v1(parsed, agents)
    if any(issue.severity == "error" for issue in issues):
        return issues
    for rule in (
        _v2, _v3, _v4, _v5, _v6, _v7, _v8, _v9, _v10, _v11,
    ):
        issues.extend(rule(parsed, agents))
    issues.extend(_warnings(parsed, agents))
    return issues


class InvalidPipeline(Exception):
    def __init__(self, issues: Sequence[Issue]) -> None:
        self.issues = list(issues)
        super().__init__(
            "; ".join(f"{issue.code}: {issue.message}" for issue in self.issues)
        )


@dataclass(frozen=True)
class Compiled:
    doc: PipelineDoc
    nodes: dict[str, PipelineNode]
    edges: dict[tuple[str, str], str]
    entry: str
    terminal: str
    fixer: str | None
    writers: set[str]
    groups: dict[str, list[str]]
    must_accept: set[str]
    must_approve: bool
    roles: dict[str, str]              # base role of each agent node
    limits: PipelineLimits


def compile(
    doc: PipelineDoc | Mapping[str, Any],
    agents: Mapping[str, AgentDoc],
) -> Compiled:
    issues = validate(doc, agents)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        raise InvalidPipeline(errors)
    parsed, _ = _coerce_doc(doc)
    assert parsed is not None
    nodes = _node_map(parsed)
    edges = {(edge.from_, edge.on): edge.to for edge in parsed.edges}
    entry = _entry_node(parsed)
    terminal = _terminal_id(parsed)
    assert entry is not None and terminal is not None
    writers = _writers(parsed, agents)
    groups: dict[str, list[str]] = {
        node.id: [
            member.id
            for member in parsed.nodes
            if isinstance(member, AgentNode) and member.group == node.id
        ]
        for node in parsed.nodes
        if isinstance(node, GroupNode)
    }
    adjacency = _adjacency(parsed)
    must_accept: set[str] = set()
    for node in parsed.nodes:
        if not isinstance(node, AgentNode) or node.group is not None:
            continue
        agent = agents.get(node.agent)
        if agent is None or _role_output(agent) != "verdict":
            continue
        if terminal not in reachable(adjacency, entry.id, without={node.id}):
            must_accept.add(node.id)
    for group_node in (node for node in parsed.nodes if isinstance(node, GroupNode)):
        if terminal in reachable(adjacency, entry.id, without={group_node.id}):
            continue
        for member in parsed.nodes:
            if (
                isinstance(member, AgentNode)
                and member.group == group_node.id
            ):
                agent = agents.get(member.agent)
                if agent is not None and _role_output(agent) == "verdict":
                    must_accept.add(member.id)
    return Compiled(
        doc=parsed,
        nodes=nodes,
        edges=edges,
        entry=entry.id,
        terminal=terminal,
        fixer=parsed.fixer,
        writers=writers,
        groups=groups,
        must_accept=must_accept,
        must_approve=any(
            isinstance(n, ApprovalNode)
            and terminal not in reachable(adjacency, entry.id, without={n.id})
            for n in parsed.nodes
        ),
        roles={n.id: agents[n.agent].role for n in parsed.nodes if isinstance(n, AgentNode)},
        limits=parsed.limits,
    )


def bundle(
    doc: PipelineDoc | Mapping[str, Any],
    agents: Mapping[str, AgentDoc | Mapping[str, Any]],
    skills: Mapping[str, str],
) -> dict[str, Any]:
    if isinstance(doc, PipelineDoc):
        pipeline = doc.model_dump(mode="json", exclude={"layout"})
    else:
        pipeline = {
            key: value for key, value in dict(doc).items() if key != "layout"
        }
    serialized_agents = {
        agent_id: (
            agent.model_dump(mode="json")
            if hasattr(agent, "model_dump")
            else dict(agent)
        )
        for agent_id, agent in agents.items()
    }
    return {
        "pipeline": pipeline,
        "agents": serialized_agents,
        "skills": {skill_id: text for skill_id, text in skills.items()},
    }


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def bundle_hash(
    doc_or_bundle: PipelineDoc | Mapping[str, Any],
    agents: Mapping[str, AgentDoc | Mapping[str, Any]] | None = None,
    skills: Mapping[str, str] | None = None,
) -> str:
    is_bundle = (
        agents is None
        and skills is None
        and isinstance(doc_or_bundle, Mapping)
        and {"pipeline", "agents", "skills"} <= set(doc_or_bundle)
    )
    payload = (
        doc_or_bundle
        if is_bundle
        else bundle(doc_or_bundle, agents or {}, skills or {})
    )
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
