"""What one ticket runs with: its project, its frozen pipeline and today's models of each agent."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from . import pipeline
from .api.schema import AgentDoc, ProjectDoc
from .config import ROLE_OUTPUT, Config, RepoConfig, RoleConfig
from .contracts import Access, ModelRef
from .docstore import DocStore, instructions
from .queue import Ticket, TicketQueue


class AssignmentError(RuntimeError):
    """The user has to change something before this ticket can run."""


@dataclass(frozen=True)
class Assignment:
    config: Config                       # the user's, narrowed to this project; roles are keyed by node
    pipeline: pipeline.Compiled
    prompts: dict[str, str]
    pipeline_hash: str


def _models(node: str, refs: list[str], config: Config) -> tuple[ModelRef, ...]:
    models = []
    for ref in refs:
        provider, _, model = ref.partition("/")
        if provider not in config.providers:
            raise AssignmentError(f"agent of {node!r} uses the provider {provider!r}, which is not configured")
        models.append(ModelRef(provider=provider, model=model))
    return tuple(models)


def role_config(node: str, agent: AgentDoc, config: Config) -> RoleConfig:
    return RoleConfig(
        models=_models(node, agent.models, config),
        access=Access(agent.access),
        output=ROLE_OUTPUT[agent.role],
        effort=agent.effort,
        timeout_s=agent.timeout_s,
        max_turns=agent.max_turns,
        escalation=_models(node, agent.escalation, config),
        escalate_after=agent.escalate_after,
    )


def project_config(config: Config, project: ProjectDoc) -> Config:
    """The configuration with the settings of one project in the places the rest of the code reads."""
    repo = RepoConfig(
        checks=tuple(project.checks), network=project.network, extra_ro_paths=tuple(project.extra_ro_paths),
    )
    sandbox = config.sandbox
    if project.check_timeout_s is not None:
        sandbox = replace(sandbox, command_timeout_s=project.check_timeout_s)
    return replace(
        config,
        sandbox=sandbox,
        git=replace(config.git, integration_branch=project.integration_branch),
        repos={os.path.realpath(project.repo): repo},
    )


def _bundle(ticket: Ticket, project: ProjectDoc, queue: TicketQueue, docs: DocStore) -> tuple[str, Mapping[str, Any]]:
    """Frozen at the first claim. A retry that starts over takes the current version."""
    if ticket.pipeline_hash and not ticket.retry_requested:
        body = queue.get_document(ticket.pipeline_hash)
        if body is None:
            raise AssignmentError(f"the pipeline {ticket.pipeline_hash[:12]} of this ticket is gone")
        return ticket.pipeline_hash, body
    if ticket.phase == "subdivide":
        wanted = project.subdivide_pipeline
    else:
        wanted = {
            "work": project.pipeline,
            "research": project.research_pipeline,
            "merge": project.devops_pipeline,
            "plan": "plan",
        }[ticket.kind]
    digest, body = docs.bundle_for(wanted)
    queue.put_document(digest, body)
    queue.set_pipeline_hash(ticket.id, digest)
    return digest, body


def assign(
    ticket: Ticket, project: ProjectDoc, *, config: Config, queue: TicketQueue, docs: DocStore,
) -> Assignment:
    """Raises InvalidPipeline or docstore.Invalid when the documents do not allow a run."""
    if not ticket.repo or os.path.realpath(ticket.repo) != os.path.realpath(project.repo):
        raise AssignmentError("this ticket belongs to a different repository than its project")
    digest, body = _bundle(ticket, project, queue, docs)
    frozen = {key: AgentDoc.model_validate(value) for key, value in body["agents"].items()}
    doc = dict(body["pipeline"])
    doc.setdefault("layout", {})        # the bundle leaves layout out; it is not part of the hash
    compiled = pipeline.compile(doc, frozen)
    skills = body["skills"]
    roles: dict[str, RoleConfig] = {}
    prompts: dict[str, str] = {}
    for node, role in compiled.roles.items():
        agent = docs.live_agent(frozen[compiled.nodes[node].agent])
        key = "lead" if role == "lead" else node
        roles[key] = role_config(node, agent, config)
        prompts[key] = instructions(agent, skills)
    narrowed = project_config(config, project)
    limits = replace(
        config.limits,
        build_rounds=compiled.limits.build_rounds,
        conflict_rounds=compiled.limits.conflict_rounds,
    )
    return Assignment(replace(narrowed, roles=roles, limits=limits), compiled, prompts, digest)
