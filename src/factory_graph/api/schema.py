"""Single source for the API: strict models, method table and generated files.

`python -m factory_graph.api.schema` prints the schema document; `--gen`
writes the generated files consumed by the UI and the Tauri bridge.
"""
from __future__ import annotations

import argparse
import json
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Pydantic warns when a field shadows BaseModel.schema; the protocol key is "schema".
warnings.filterwarnings(
    "ignore", message='Field name "schema".*', category=UserWarning, module=__name__
)

ID_PATTERN = r"^[a-z][a-z0-9-]{0,31}$"
HASH_PATTERN = r"^[0-9a-f]{64}$"
SHA_PATTERN = r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$"
TIMESTAMP_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?(?:\+00:00|Z)$"
)
MODEL_REF_PATTERN = r"^[^/\s]+/\S+$"

Id = Annotated[str, Field(pattern=ID_PATTERN)]
NodeId = Annotated[str, Field(pattern=ID_PATTERN)]
Hash = Annotated[str, Field(pattern=HASH_PATTERN)]
Sha = Annotated[str, Field(pattern=SHA_PATTERN)]
Timestamp = Annotated[str, Field(pattern=TIMESTAMP_PATTERN)]
ModelRefStr = Annotated[str, Field(pattern=MODEL_REF_PATTERN)]


class _Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, validate_by_name=True, validate_by_alias=True
    )


class _Loose(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)


# --- enums as literals -------------------------------------------------------

TicketKind = Literal["work", "research", "merge", "plan"]
TicketTemplate = Literal["free", "feature", "bug", "refactor", "research", "plan"]
Priority = Literal["high", "normal", "low"]
TicketState = Literal["queued", "running", "needs_you", "failed", "done", "cancelled", "split"]
TicketPhase = Literal["work", "subdivide"]
TicketStart = Literal["auto", "now", "hold"]
ChangeState = Literal["pending", "applied", "moved"]
ChangeEffect = Literal["added", "reopened", "new_ticket"]
RunState = Literal["running", "ok", "failed", "limit", "timeout", "interrupted"]
JobKind = Literal["chat", "preflight"]
JobState = Literal["queued", "running", "done", "failed", "cancelled"]
MergeState = Literal["preparing", "ready", "merged", "stale", "discarded"]
ProposalState = Literal["pending", "confirmed", "dismissed"]
RequestState = Literal["pending", "confirmed", "discarded"]
ProposalKind = Literal[
    "ticket.create", "ticket.change", "ticket.start", "ticket.cancel",
    "ticket.retry", "ticket.priority",
    "ticket.interrupt", "ticket.answer", "ticket.reject",
    "branch_merge.create", "branch_merge.renew", "branch_merge.discard",
    "merge.prepare", "merge.discard",
    "project.update", "project.pause", "project.remove",
    "chat.set_model", "open",
]
PipelineKind = Literal["work", "research", "merge", "subdivide", "plan"]
BaseRole = Literal[
    "lead", "product", "architect", "design", "build", "qa", "security",
    "release", "review", "chat", "intake", "splitter",
]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
AccessLevel = Literal["read", "verify", "write"]
Outcome = Literal[
    "ok", "accept", "reject", "pass", "fail", "yes", "no", "answered",
    "approved", "rejected", "clean", "conflict",
]
ConditionField = Literal[
    "template", "priority", "planned", "round", "changed_files", "diff_chars",
]
ConditionOp = Literal["in", "any_glob", "gt"]
MergeReason = Literal[
    "nothing", "no_target", "target_moved", "dirty", "untracked",
    "in_progress", "failed", "branches", "target_rewritten", "too_many",
    "changes_gone",
]
BranchReason = Literal[
    "encoding", "name", "symbolic", "not_commit", "missing", "moved",
    "integration", "ticket", "destination", "duplicate", "contained",
    "unrelated", "filters",
]
RepoErrorReason = Literal[
    "not_git", "no_commits", "lfs", "bare", "duplicate", "branch",
    "not_empty", "is_repo", "location", "folder_name", "create_failed",
]
KeysErrorReason = Literal["unknown_name", "bad_value", "store_failed"]
NoticeCode = Literal[
    "ticket_done", "ticket_needs_you", "ticket_failed", "ticket_split", "ticket_fixing",
    "providers_unavailable", "project_paused", "merge_ready",
]

EventKind = Literal[
    "created", "claimed", "needs_you", "answered", "released", "done", "failed",
    "cancelled", "cancel_requested", "new_generation", "secured", "secure_error",
    "cleanup_error", "stage", "run_started", "run_finished", "tool", "text",
    "usage", "checks", "change", "project", "document", "settings", "job",
    "chat", "merge", "try", "notice", "retried", "priority", "started",
    "interrupted", "warning", "run_model", "turn_continued", "split",
    "split_requested", "auto_fix",
]


# --- shared types (3.3) ------------------------------------------------------

class Issue(_Strict):
    path: str
    code: str
    message: str
    node_id: Id | None = None
    severity: Literal["error", "warning"]


class ProjectDocInput(_Strict):
    schema: Literal[1]
    name: str
    repo: str
    mode: Literal["manual", "auto"]
    checks: list[str]
    network: bool | None = None
    extra_ro_paths: list[str]
    check_timeout_s: int | None = Field(default=None, ge=10, le=7200)
    integration_branch: str
    target_branch: str | None = None
    pipeline: Id
    research_pipeline: Id
    devops_pipeline: Id
    subdivide_pipeline: Id = "subdivide"
    try_command: str | None = None
    try_network: bool
    on_stop: Literal["ask", "fix"] = "ask"


class ProjectDoc(ProjectDocInput):
    id: Id


class ProjectCounts(_Strict):
    queued: int
    running: int
    needs_you: int
    failed: int
    requests: int


class Question(_Strict):
    interrupt_id: str | None = None
    kind: str
    question: str
    context: dict[str, Any]


class Change(_Strict):
    id: int
    text: str
    state: ChangeState
    effect: ChangeEffect | None = None
    new_ticket_id: Id | None = None
    created_at: Timestamp
    applied_at: Timestamp | None = None


class TicketRow(_Strict):
    id: Id
    project_id: Id | None = None
    title: str
    kind: TicketKind
    template: TicketTemplate
    priority: Priority
    state: TicketState
    phase: TicketPhase = "work"
    start: TicketStart
    stage: str | None = None
    question_kind: str | None = None
    created_at: Timestamp
    updated_at: Timestamp
    parent_id: Id | None = None
    not_before: Timestamp | None = None
    error: str | None = None


class TicketPipeline(_Strict):
    hash: Hash
    id: Id
    name: str


class WaitsFor(_Strict):
    id: Id
    title: str


class Repair(_Strict):
    """What the service did by itself with a stop."""
    at: Timestamp
    step: Literal["look", "fix", "stronger", "split", "failed"]
    kind: str
    what: str
    why: str
    did: list[str]


class Ticket(TicketRow):
    details: str
    fields: dict[str, Any]
    assumptions: list[str]
    plan_assumptions: list[str]
    checks: list[str]
    question: Question | None = None
    result: dict[str, Any] | None = None
    pipeline: TicketPipeline | None = None
    changes: list[Change]
    generation: int
    attempts: int
    repairs: list[Repair]
    waits_for: WaitsFor | None = None       # the ticket of the same plan or split that goes first
    asks: Literal["person", "permission", "budget", "tries", "nothing"] | None = None


class Usage(_Strict):
    model: str
    calls: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class Run(_Strict):
    id: int
    generation: int
    node: str
    agent: Id | None = None
    role: BaseRole | None = None
    round: int
    tree: Sha | None = None
    state: RunState
    resumes: int
    started_at: Timestamp
    ended_at: Timestamp | None = None
    model: str | None = None
    handovers: list[str]
    output: dict[str, Any] | None = None
    error: str | None = None
    usage: list[Usage]


class Event(_Strict):
    seq: int
    at: Timestamp
    project_id: Id | None = None
    ticket_id: Id | None = None
    run_id: int | None = None
    kind: EventKind
    data: dict[str, Any]


class DocRow(_Strict):
    id: Id
    name: str
    hash: Hash
    builtin: bool
    modified: bool
    issues: list[Issue]


class Job(_Strict):
    id: Id
    kind: JobKind
    state: JobState
    result: dict[str, Any] | None = None
    error: str | None = None


class MergeTicket(_Strict):
    id: Id
    title: str


class MergeBlocked(_Strict):
    reason: str
    files: list[str] | None = None
    path: str | None = None
    command: str | None = None


class Merge(_Strict):
    ticket_id: Id
    state: MergeState
    target_branch: str
    target_sha: Sha
    integration_sha: Sha
    merge_sha: Sha | None = None
    blocked: MergeBlocked | None = None
    kept: int = 0                   # files with uncommitted changes that the merge leaves as they are


class MergeStatus(_Strict):
    ahead: int
    behind: int
    tickets: list[MergeTicket]
    current: Merge | None = None


class BranchTip(_Strict):
    name: str = Field(min_length=1, max_length=255)
    sha: Sha


class BranchRow(_Strict):
    name: str
    sha: Sha | None = None
    date: str | None = None
    subject: str
    ahead: int | None = None
    behind: int | None = None
    checked_out: str | None = None
    dirty: bool
    source_reason: BranchReason | None = None
    target_reason: BranchReason | None = None


class BranchList(_Strict):
    target: BranchTip | None = None
    branches: list[BranchRow]
    truncated: bool


class BranchRefusal(_Strict):
    name: str
    reason: BranchReason


class BranchMergeSource(_Strict):
    name: str
    sha: Sha
    state: Literal["done", "current", "waiting"] | None = None      # null: not known, see BranchMerge.checked
    now: Literal["same", "moved", "gone"] | None = None
    inside: str | None = None       # an earlier branch of the list that already contains this one


class BranchMerge(_Strict):
    ticket_id: Id
    state: MergeState
    ticket_state: TicketState
    target_branch: str
    target_sha: Sha
    merge_sha: Sha | None = None
    sources: list[BranchMergeSource]
    blocked: MergeBlocked | None = None
    kept: int = 0                   # files with uncommitted changes that the merge leaves as they are
    checked: bool                   # false: git was busy or slow, and this is only what was stored


class Project(_Strict):
    doc: ProjectDoc
    hash: Hash
    paused: bool
    pause_reason: str | None = None
    counts: ProjectCounts
    active_ticket: Id | None = None
    merge: MergeStatus
    issues: list[Issue]


class PreflightQuestion(_Strict):
    question: str
    why: str
    suggestion: str


class Complexity(_Strict):
    level: Literal["small", "medium", "large"]
    why: str = Field(min_length=1, max_length=600)


class Preflight(_Strict):
    understood: list[str] = Field(max_length=8)
    assumptions: list[str] = Field(max_length=8)
    questions: list[PreflightQuestion] = Field(max_length=5)
    complexity: Complexity | None = None


class Proposal(_Strict):
    id: int
    kind: ProposalKind
    params: dict[str, Any]
    state: ProposalState
    result: Any | None = None


# --- pipelines as data (4.1) -------------------------------------------------

class PipelineLimits(_Strict):
    build_rounds: int = Field(ge=1, le=10)
    conflict_rounds: int = Field(ge=0, le=5)


class Point(_Strict):
    x: int | float
    y: int | float


class AgentNode(_Strict):
    id: NodeId
    type: Literal["agent"]
    agent: Id
    optional: bool
    group: Id | None = None


class GroupNode(_Strict):
    id: NodeId
    type: Literal["group"]
    label: str


class ChecksNode(_Strict):
    id: NodeId
    type: Literal["checks"]


class QuestionNode(_Strict):
    id: NodeId
    type: Literal["question"]
    text: str


class ApprovalNode(_Strict):
    id: NodeId
    type: Literal["approval"]


class ConditionTest(_Strict):
    field: ConditionField
    op: ConditionOp
    value: list[str] | int


class ConditionNode(_Strict):
    id: NodeId
    type: Literal["condition"]
    test: ConditionTest


class MergeNode(_Strict):
    id: NodeId
    type: Literal["merge"]


class IntegrateNode(_Strict):
    id: NodeId
    type: Literal["integrate"]


class ReportNode(_Strict):
    id: NodeId
    type: Literal["report"]


class SplitNode(_Strict):
    id: NodeId
    type: Literal["split"]


PipelineNode = Annotated[
    Union[
        AgentNode, GroupNode, ChecksNode, QuestionNode, ApprovalNode,
        ConditionNode, MergeNode, IntegrateNode, ReportNode, SplitNode,
    ],
    Field(discriminator="type"),
]


class Edge(_Strict):
    from_: NodeId = Field(alias="from")
    on: Outcome
    to: NodeId


class PipelineDoc(_Strict):
    schema: Literal[1]
    id: Id
    name: str
    kind: PipelineKind
    nodes: list[PipelineNode] = Field(max_length=40)
    edges: list[Edge]
    fixer: Id | None = None
    limits: PipelineLimits
    layout: dict[Id, Point]


# --- agents as documents (5) -------------------------------------------------

LEGACY_BUILTIN_AGENTS: dict[str, dict[str, str]] = {'architect': {'description': 'Define la estructura técnica y el plan de archivos antes de programar.',
               'name': 'Architect',
               'old_description': 'Dibuja el plano antes de que nadie toque una sola línea.',
               'old_name': 'Vera'},
 'build': {'description': 'Implementa los cambios en el código y corrige lo que rechazan las revisiones.',
           'name': 'Builder',
           'old_description': 'Le gusta ver el código funcionando y lo arregla sin vueltas.',
           'old_name': 'Tano'},
 'chat': {'description': 'Arma tickets a partir de la conversación y pide confirmación antes de crear nada.',
          'name': 'Chat',
          'old_description': 'Responde claro, arma ticket y espera tu confirmación.',
          'old_name': 'Sofi'},
 'design': {'description': 'Especifica la interfaz, los estados y la experiencia de usuario.',
            'name': 'Design',
            'old_description': 'Piensa en quien va a usar la pantalla antes que en el dibujo.',
            'old_name': 'Abril'},
 'intake': {'description': 'Hace preguntas sobre el pedido para completar el ticket antes de planificarlo.',
            'name': 'Intake',
            'old_description': 'Escucha el pedido y te devuelve preguntas justas.',
            'old_name': 'Tomi'},
 'lead': {'description': 'Planifica el ticket, asigna tareas y decide cuándo hace falta cada agente.',
          'name': 'Lead',
          'old_description': 'Reparte el juego y no se guarda ninguna duda.',
          'old_name': 'Rosario'},
 'merge-reviewer': {'description': 'Revisa los cambios del merge y decide si se puede integrar.',
                    'name': 'Merge Reviewer',
                    'old_description': 'Revisa la mezcla con calma y sin mirar para otro lado.',
                    'old_name': 'Nico'},
 'merge-tester': {'description': 'Corre los checks y prueba el merge antes de integrarlo.',
                  'name': 'Merge Tester',
                  'old_description': 'Prueba el merge como si fuera a producción.',
                  'old_name': 'Cami'},
 'product': {'description': 'Escucha el pedido y lo convierte en requisitos y criterios de aceptación.',
             'name': 'Product',
             'old_description': 'Escucha al usuario y lo traduce en pasos concretos.',
             'old_name': 'Lucho'},
 'qa': {'description': 'Ejecuta los checks y verifica que el trabajo cumpla los criterios.',
        'name': 'QA',
        'old_description': 'Prueba todo dos veces y te avisa con cariño.',
        'old_name': 'Mili'},
 'release': {'description': 'Verifica la configuración y los requisitos del despliegue.',
             'name': 'Release',
             'old_description': 'Ordena el despliegue y avisa si algo no está listo.',
             'old_name': 'Quique'},
 'researcher': {'description': 'Investiga el repositorio y entrega un informe con hallazgos y fuentes.',
                'name': 'Research',
                'old_description': 'Pregunta primero y vuelve con datos, no con suposiciones.',
                'old_name': 'Nora'},
 'resolver': {'description': 'Resuelve conflictos de merge en una copia aparte y deja la rama lista.',
              'name': 'Conflict Resolver',
              'old_description': 'Mete mano en el conflicto y deja todo prolijo.',
              'old_name': 'Rulo'},
 'review': {'description': 'Revisa el código y los cambios, y deja observaciones por severidad.',
            'name': 'Reviewer',
            'old_description': 'Lee con lupa y devuelve notas claras para mejorar.',
            'old_name': 'Elsa'},
 'security': {'description': 'Revisa el cambio en busca de riesgos de seguridad y de datos.',
              'name': 'Security',
              'old_description': 'Cuida los datos ajenos como si fueran propios.',
              'old_name': 'Bruno'}}

class AgentDoc(_Strict):
    schema: Literal[1]
    id: Id
    name: str
    description: str = Field(max_length=120)
    role: BaseRole
    prompt: str | None = Field(default=None, max_length=32768)
    models: list[ModelRefStr] = Field(min_length=1, max_length=5)
    escalation: list[ModelRefStr] = Field(max_length=3)
    escalate_after: int = Field(ge=1, le=5)
    effort: Effort | None
    access: AccessLevel
    timeout_s: int = Field(ge=60, le=14400)
    max_turns: int = Field(ge=1, le=500)
    skills: list[Id] = Field(max_length=4)

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_fields(cls, data: Any) -> Any:
        """Old stored or exported agents carried "look" and "personality". Ignore the former and map the latter."""
        if not isinstance(data, dict):
            return data
        upgraded = dict(data)
        upgraded.pop("look", None)
        if "personality" in upgraded:
            personality = upgraded.pop("personality")
            upgraded.setdefault("description", personality)
        agent_id = upgraded.get("id")
        legacy = LEGACY_BUILTIN_AGENTS.get(agent_id) if isinstance(agent_id, str) else None
        if legacy is not None:
            if upgraded.get("name") == legacy["old_name"]:
                upgraded["name"] = legacy["name"]
            if upgraded.get("description") == legacy["old_description"]:
                upgraded["description"] = legacy["description"]
        return upgraded


# --- 3.4 system, settings, doctor -------------------------------------------

class SystemHelloParams(_Strict):
    client: str
    version: str
    notify: bool
    external: str | None = Field(default=None, max_length=200)


class SystemHelloResult(_Strict):
    api: Literal[1]
    version: str
    pid: int
    started_at: Timestamp
    cursor: int


class WorkerInfo(_Strict):
    ticket_id: Id
    project_id: Id
    pid: int
    started_at: Timestamp


class SystemStatusParams(_Strict):
    pass


class SystemStatusResult(_Strict):
    workers: list[WorkerInfo]
    jobs: int
    socket: str
    db_version: int
    unscheduled_repos: list[str]


class Availability(_Strict):
    available: bool


class ServiceInfo(_Strict):
    unit: str | None = None


class SystemDoctorParams(_Strict):
    pass


class SystemDoctorResult(_Strict):
    git: dict[str, Any]
    sandbox: dict[str, Any]
    keys: list[dict[str, Any]]
    claude_code: list[dict[str, Any]]
    roles: list[dict[str, Any]]
    keyring: Availability
    notify: Availability
    service: ServiceInfo


class SystemPathParams(_Strict):
    kind: Literal["repo", "integration", "try"]
    id: Id


class SystemPathResult(_Strict):
    path: str


class SettingsGetParams(_Strict):
    pass


class SettingsResult(_Strict):
    values: dict[str, Any]
    defaults: dict[str, Any]
    pinned: list[str]
    hash: Hash


class SettingsSetParams(_Strict):
    changes: dict[str, Any]
    base_hash: Hash


class SettingsSetResult(SettingsResult):
    pass


class LanguageGetParams(_Strict):
    pass


class LanguageResult(_Strict):
    language: Literal["es", "en"]


class LanguageSetParams(_Strict):
    language: Literal["es", "en"]


class LanguageSetResult(LanguageResult):
    pass


# --- 3.5 projects ------------------------------------------------------------

class ProjectProbeParams(_Strict):
    path: str


class ProjectProbeResult(_Strict):
    repo: str
    branches: list[str]
    current_branch: str | None = None
    dirty: bool
    suggested: ProjectDoc


class ProjectListParams(_Strict):
    pass


class UnregisteredRepo(_Strict):
    repo: str
    tickets: int


class ProjectListResult(_Strict):
    projects: list[Project]
    unregistered: list[UnregisteredRepo]
    cursor: int


class ProjectAddParams(_Strict):
    doc: ProjectDocInput


class ProjectAddResult(Project):
    pass


class ProjectCreateParams(_Strict):
    location: str
    folder: str
    name: str
    mode: Literal["manual", "auto"] = "manual"
    target_branch: str = "main"
    checks: list[str] = Field(default_factory=list)


class ProjectUpdateParams(_Strict):
    doc: ProjectDoc
    base_hash: Hash


class ProjectUpdateResult(Project):
    pass


class ProjectRemoveParams(_Strict):
    id: Id


class ProjectRemoveResult(_Strict):
    pass


class ProjectPauseParams(_Strict):
    id: Id
    paused: bool


class ProjectPauseResult(Project):
    pass


# --- 3.6 tickets -------------------------------------------------------------

class TicketListParams(_Strict):
    project_id: Id | None = None
    states: list[TicketState] | None = None
    limit: int = Field(ge=1, le=200)
    before: Id | None = None


class TicketListResult(_Strict):
    tickets: list[TicketRow]
    cursor: int


class TicketGetParams(_Strict):
    id: Id


class TicketGetResult(_Strict):
    ticket: Ticket
    runs: list[Run]
    cursor: int


class TicketPreflightParams(_Strict):
    project_id: Id
    template: TicketTemplate
    title: str
    fields: dict[str, Any]


class TicketPreflightResult(_Strict):
    job_id: Id


class TicketAnswer(_Strict):
    question: str
    answer: str


class TicketCreateParams(_Strict):
    project_id: Id
    template: TicketTemplate
    title: str
    fields: dict[str, Any]
    priority: Priority
    assumptions: list[str]
    answers: list[TicketAnswer]
    start: bool
    client_key: str | None = None


class TicketCreateResult(Ticket):
    pass


class TicketUpdateParams(_Strict):
    id: Id
    title: str
    fields: dict[str, Any]
    assumptions: list[str]


class TicketUpdateResult(Ticket):
    pass


class TicketStartParams(_Strict):
    id: Id


class TicketStartResult(TicketRow):
    pass


class TicketInterruptParams(_Strict):
    id: Id


class TicketInterruptResult(TicketRow):
    pass


class TicketChangeParams(_Strict):
    id: Id
    text: str
    now: bool


PredictedEffect = Literal["added", "reopened", "new_ticket"]


class TicketChangeResult(_Strict):
    change: Change
    predicted: PredictedEffect
    ticket_id: Id


class TicketAnswerParams(_Strict):
    id: Id
    interrupt_id: str | None = None
    text: str


class TicketAnswerResult(TicketRow):
    pass


class TicketFixParams(_Strict):
    """Apply the changes that the question of the ticket shows. There is nothing to choose here."""
    id: Id
    interrupt_id: str


class TicketFixResult(TicketRow):
    pass


class TicketDiagnoseParams(_Strict):
    id: Id
    interrupt_id: str


class TicketDiagnoseResult(TicketRow):
    pass


class TicketApproveParams(_Strict):
    id: Id
    interrupt_id: str
    tree: Sha


class TicketApproveResult(TicketRow):
    pass


class TicketRejectParams(_Strict):
    id: Id
    interrupt_id: str
    tree: Sha
    feedback: str


class TicketRejectResult(TicketRow):
    pass


class TicketCancelParams(_Strict):
    id: Id


class TicketCancelResult(TicketRow):
    pass


class TicketRetryParams(_Strict):
    id: Id


class TicketRetryResult(TicketRow):
    pass


class TicketPriorityParams(_Strict):
    id: Id
    priority: Priority


class TicketPriorityResult(TicketRow):
    pass


class TicketDiffParams(_Strict):
    id: Id
    path: str | None = None
    offset: int = Field(ge=0)
    limit: int = Field(ge=0, le=200000)


class TicketDiffResult(_Strict):
    files: list[str]
    text: str
    total: int
    truncated: bool
    live: bool


class TicketTryParams(_Strict):
    id: Id
    run: bool


class TicketTryResult(_Strict):
    path: str
    running: bool


class TicketTryStopParams(_Strict):
    id: Id


class TicketTryStopResult(_Strict):
    pass


# --- 3.7 runs and events -----------------------------------------------------

class RunGetParams(_Strict):
    id: int


class RunGetResult(Run):
    pass


class EventListParams(_Strict):
    ticket_id: Id | None = None
    project_id: Id | None = None
    run_id: int | None = Field(default=None, ge=0, le=2**63 - 1)
    kinds: list[str] | None = None
    before: int | None = Field(default=None, ge=0, le=2**63 - 1)
    after: int | None = Field(default=None, ge=0, le=2**63 - 1)
    limit: int = Field(ge=1, le=500)


class EventListResult(_Strict):
    events: list[Event]
    cursor: int


class EventSubscribeParams(_Strict):
    cursor: int | None = Field(default=None, ge=0, le=2**63 - 1)
    ticket_id: Id | None = None
    project_id: Id | None = None
    kinds: list[str] | None = None


class EventSubscribeResult(_Strict):
    subscription: int
    cursor: int


class EventUnsubscribeParams(_Strict):
    subscription: int


class EventUnsubscribeResult(_Strict):
    pass


# --- 3.8 pipelines, agents, skills, import ----------------------------------

class PipelineListParams(_Strict):
    pass


class PipelineRow(DocRow):
    kind: PipelineKind


class PipelineDefaults(_Strict):
    work: Id
    research: Id
    merge: Id
    subdivide: Id


class PipelineListResult(_Strict):
    pipelines: list[PipelineRow]
    defaults: PipelineDefaults


class PipelineGetParams(_Strict):
    id: Id | None = None
    hash: Hash | None = None

    @model_validator(mode="after")
    def _one_selector(self) -> "PipelineGetParams":
        if (self.id is None) == (self.hash is None):
            raise ValueError("exactly one of id or hash is required")
        return self


class PipelineGetResult(_Strict):
    doc: PipelineDoc
    hash: Hash
    builtin: bool
    agents: dict[str, AgentDoc]
    issues: list[Issue]


class PipelineValidateParams(_Strict):
    doc: PipelineDoc


class PipelineValidateResult(_Strict):
    issues: list[Issue]


class PipelineSaveParams(_Strict):
    doc: PipelineDoc
    base_hash: Hash | None = None


class PipelineSaveResult(_Strict):
    hash: Hash
    issues: list[Issue]


class PipelineDeleteParams(_Strict):
    id: Id


class PipelineDeleteResult(_Strict):
    pass


class PipelineSetDefaultParams(_Strict):
    kind: PipelineKind
    id: Id


class PipelineSetDefaultResult(_Strict):
    pass


class AgentListParams(_Strict):
    pass


class AgentListResult(_Strict):
    agents: list[DocRow]


class AgentGetParams(_Strict):
    id: Id | None = None
    hash: Hash | None = None

    @model_validator(mode="after")
    def _one_selector(self) -> "AgentGetParams":
        if (self.id is None) == (self.hash is None):
            raise ValueError("exactly one of id or hash is required")
        return self


class AgentGetResult(_Strict):
    doc: AgentDoc
    hash: Hash
    builtin: bool
    issues: list[Issue]


class AgentInstructionsParams(_Strict):
    id: Id
    pipeline_hash: Hash | None = None


class AgentInstructionsResult(_Strict):
    text: str


class AgentSaveParams(_Strict):
    doc: AgentDoc
    base_hash: Hash | None = None


class AgentSaveResult(_Strict):
    hash: Hash
    issues: list[Issue]


class AgentDeleteParams(_Strict):
    id: Id


class AgentDeleteResult(_Strict):
    pass


class SkillRow(_Strict):
    id: Id
    name: str
    description: str
    hash: Hash
    origin: str


class SkillListParams(_Strict):
    pass


class SkillListResult(_Strict):
    skills: list[SkillRow]


class SkillGetParams(_Strict):
    id: Id


class SkillGetResult(_Strict):
    id: Id
    text: str
    hash: Hash
    origin: str


class SkillDeleteParams(_Strict):
    id: Id


class SkillDeleteResult(_Strict):
    pass


class ExportGetParams(_Strict):
    kind: Literal["pipeline", "agent"]
    id: Id


class ExportGetResult(_Strict):
    name: str
    content: str


class ImportItem(_Strict):
    kind: Literal["pipeline", "agent", "skill"]
    id: Id
    action: Literal["create", "replace"]
    name: str


class ImportAccess(_Strict):
    agent: Id
    from_: str | None = Field(default=None, alias="from")
    to: str


class ImportModel(_Strict):
    agent: Id
    from_: list[str] = Field(alias="from")
    to: list[str]
    sends_code_to: list[str]


class ImportApprovalChange(_Strict):
    pipeline: Id
    node: Id
    action: Literal["added", "removed"]


class ImportControlLoss(_Strict):
    pipeline: Id
    node: Id
    control: Literal["approval", "review", "qa", "security"]


class ImportConditionChange(_Strict):
    pipeline: Id
    node: Id
    kind: Literal["condition", "question"]
    action: Literal["added", "removed", "changed", "bypassed", "rewired"]
    from_: str | ConditionTest | None = Field(default=None, alias="from")
    to: str | ConditionTest | None = None
    exit: Literal["yes", "no"] | None = None
    from_target: Id | None = None
    to_target: Id | None = None


class ImportOptionalChange(_Strict):
    pipeline: Id
    node: Id
    agent: Id
    role: BaseRole
    from_: bool = Field(alias="from")
    to: bool | None = None
    action: Literal["changed", "removed"] = "changed"
    new_agent: Id | None = None
    new_role: BaseRole | None = None


class ImportPromptChange(_Strict):
    agent: Id
    action: Literal["added", "removed", "changed"]
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class ImportEscalationChange(_Strict):
    agent: Id
    from_: list[str] = Field(alias="from")
    to: list[str]


class ImportSkillChange(_Strict):
    agent: Id
    from_: list[Id] = Field(alias="from")
    to: list[Id]


class ImportProvider(_Strict):
    provider: Id
    base_url: str | None = None
    used_by: list[Id]


class PromptText(_Strict):
    agent: Id
    text: str


class SkillText(_Strict):
    id: Id
    text: str


class Bundle(_Strict):
    factory_graph_bundle: Literal[1]
    pipelines: list[PipelineDoc]
    agents: list[AgentDoc]
    skills: list[SkillText]


class ImportPreview(_Strict):
    preview_hash: Hash
    items: list[ImportItem]
    access: list[ImportAccess]
    approvals: list[ImportApprovalChange]
    optionals: list[ImportOptionalChange]
    lost_controls: list[ImportControlLoss]
    condition_changes: list[ImportConditionChange]
    route_changes: list[Id]
    unreadable_pipelines: list[Id]
    prompt_changes: list[ImportPromptChange]
    skill_changes: list[ImportSkillChange]
    models: list[ImportModel]
    escalations: list[ImportEscalationChange]
    providers: list[ImportProvider]
    affected_agents: list[Id]
    prompts: list[PromptText]
    skills: list[SkillText]
    commands: list[Any]
    network: list[Any]
    issues: list[Issue]


class ImportPreviewParams(_Strict):
    content: str = Field(max_length=1_048_576)


class ImportPreviewResult(ImportPreview):
    pass


class SavedDoc(_Strict):
    kind: Literal["pipeline", "agent", "skill"]
    id: Id


class ImportApplyParams(_Strict):
    content: str = Field(max_length=1_048_576)
    preview_hash: Hash


class ImportApplyResult(_Strict):
    saved: list[SavedDoc]


# --- 3.9 providers and keys --------------------------------------------------

class ClaudeStatus(_Strict):
    binary_exists: bool
    signed_in: bool


class ProviderInfo(_Strict):
    id: Id
    harness: str
    kind: Literal["openai", "anthropic"] | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    key: Literal["present", "missing", "not_needed"]
    key_store: str | None = None
    claude: ClaudeStatus | None = None
    pinned: bool


class ProviderListParams(_Strict):
    pass


class ProviderListResult(_Strict):
    providers: list[ProviderInfo]


class ProviderModel(_Strict):
    id: str
    detail: str | None = None


class ProviderModelsParams(_Strict):
    id: Id
    refresh: bool = False


class ProviderModelsResult(_Strict):
    models: list[ProviderModel]
    source: Literal["live", "fixed", "none"]
    fetched_at: Timestamp | None = None
    truncated: bool
    problem: Literal[
        "no_key", "refused", "unreachable", "timeout", "bad_reply",
        "not_offered", "address",
    ] | None = None


class ProviderUsageMeter(_Strict):
    name: Literal["session", "weekly", "monthly"]
    percent: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: Timestamp | None = None
    limited: bool


class ProviderUsageParams(_Strict):
    id: Id
    refresh: bool = False


class ProviderUsageResult(_Strict):
    meters: list[ProviderUsageMeter]
    fetched_at: Timestamp | None = None
    problem: Literal[
        "not_offered", "no_key", "refused", "unreachable", "timeout", "bad_reply",
    ] | None = None


class ProviderSaveParams(_Strict):
    id: Id
    kind: Literal["openai", "anthropic"]
    base_url: str | None = None
    api_key_env: str
    session_header: str | None = None
    supports_reasoning_effort: bool | None = None


class ProviderSaveResult(ProviderInfo):
    pass


class ProviderRemoveParams(_Strict):
    id: Id


class ProviderRemoveResult(_Strict):
    pass


class KeySetParams(_Strict):
    name: str
    value: str


class KeySetResult(_Strict):
    name: str
    store: str


class KeyClearParams(_Strict):
    name: str


class KeyClearResult(_Strict):
    pass


# --- 3.10 chat ---------------------------------------------------------------

class ThreadInfo(_Strict):
    id: Id
    title: str
    created_at: Timestamp
    last_at: Timestamp
    model: ModelRefStr | None = None
    pending_job_id: Id | None = None
    pending_job_state: Literal["queued", "running"] | None = None


class ChatThreadsParams(_Strict):
    project_id: Id


class ChatThreadsResult(_Strict):
    threads: list[ThreadInfo]


class ChatCreateParams(_Strict):
    project_id: Id


class ChatCreateResult(ThreadInfo):
    pass


class ChatArchiveParams(_Strict):
    thread_id: Id


class ChatArchiveResult(_Strict):
    pass


class ChatSetModelParams(_Strict):
    thread_id: Id
    model: ModelRefStr | None = None


class ChatSetModelResult(ThreadInfo):
    pass


class ChatMessage(_Strict):
    id: int
    author: Literal["user", "factory"]
    text: str
    created_at: Timestamp
    proposals: list[Proposal]


class ChatMessagesParams(_Strict):
    thread_id: Id
    before: int | None = None
    limit: int = Field(ge=1, le=100)


class ChatMessagesResult(_Strict):
    messages: list[ChatMessage]
    pending_job: Job | None = None
    cursor: int


class ChatSendParams(_Strict):
    thread_id: Id
    text: str = Field(max_length=32768)


class ChatSendResult(_Strict):
    message_id: int
    job_id: Id


class JobGetParams(_Strict):
    id: Id


class JobGetResult(Job):
    pass


class JobCancelParams(_Strict):
    id: Id


class JobCancelResult(Job):
    pass


class ProposalConfirmParams(_Strict):
    id: int
    params: dict[str, Any] | None = None


class ProposalConfirmResult(_Strict):
    proposal: Proposal
    result: Any


class ProposalDismissParams(_Strict):
    id: int


class ProposalDismissResult(Proposal):
    pass


# --- 3.11 merges -------------------------------------------------------------

class MergeStatusParams(_Strict):
    project_id: Id


class MergeStatusResult(MergeStatus):
    pass


class MergePrepareParams(_Strict):
    project_id: Id


class MergePrepareResult(Merge):
    pass


class MergeApplyParams(_Strict):
    ticket_id: Id
    merge_sha: Sha


class MergeApplyResult(Merge):
    pass


class MergeDiscardParams(_Strict):
    ticket_id: Id


class MergeDiscardResult(_Strict):
    pass


# --- merges of local branches (section 1) ------------------------------------

class BranchListParams(_Strict):
    project_id: Id
    target: str | None = None


class BranchListResult(BranchList):
    pass


class BranchMergeListParams(_Strict):
    project_id: Id


class BranchMergeListResult(_Strict):
    merges: list[BranchMerge]


class BranchMergeGetParams(_Strict):
    ticket_id: Id


class BranchMergeGetResult(_Strict):
    merge: BranchMerge | None = None


class BranchMergeCreateParams(_Strict):
    project_id: Id
    target: BranchTip
    sources: list[BranchTip] = Field(min_length=1, max_length=10)
    client_key: str = Field(max_length=64)

    @field_validator("client_key")
    @classmethod
    def _not_reserved(cls, value: str) -> str:
        if value.startswith(("renew:", "join:")):
            raise ValueError("this prefix is reserved for branch_merge.renew and merge.join")
        return value


class BranchMergeCreateResult(BranchMerge):
    pass


class BranchMergeRenewParams(_Strict):
    ticket_id: Id


class BranchMergeRenewResult(BranchMerge):
    pass


class MergeJoinParams(_Strict):
    ticket_id: Id
    merge_sha: Sha


class MergeJoinResult(BranchMerge):
    pass


class BranchMergeApplyParams(_Strict):
    ticket_id: Id
    merge_sha: Sha


class BranchMergeApplyResult(BranchMerge):
    pass


class BranchMergeDiscardParams(_Strict):
    ticket_id: Id


class BranchMergeDiscardResult(_Strict):
    pass


# --- 3.13 external chats and requests ----------------------------------------

class ExternalProject(_Strict):
    id: Id
    name: str


class ExternalStatus(_Strict):
    request_id: Id | None = None
    request_state: RequestState | None = None
    kind: Literal["ticket", "change", "checks"] | None = None
    project_id: Id
    title: str
    ticket_id: Id | None = None
    new_ticket_id: Id | None = None
    ticket_state: TicketState | None = None
    waiting_for: Literal["approval", "answer"] | None = None
    repeated: bool


class Request(_Strict):
    id: Id
    kind: Literal["ticket", "change", "checks"]
    state: RequestState
    project_id: Id
    ticket_id: Id | None = None
    title: str
    template: str | None = None
    text: str
    client: str
    created_at: Timestamp
    decided_at: Timestamp | None = None
    outcome: Literal[
        "applied", "on_retry", "after_answer", "after_approval", "new_ticket", "cancelled"
    ] | None = None
    checks: list[str] | None = None             # kind "checks": the proposed commands, in full
    checks_changed: bool | None = None          # kind "checks": the project's checks moved since filing


class ExternalProjectsParams(_Strict):
    pass


class ExternalProjectsResult(_Strict):
    projects: list[ExternalProject]


class ExternalCreateParams(_Strict):
    project_id: Id
    template: Literal["feature", "bug", "refactor", "research"]
    title: str
    fields: dict[str, Any]


class ExternalChangeParams(_Strict):
    id: Id
    text: str


class ExternalChecksParams(_Strict):
    project_id: Id
    checks: list[str] = Field(max_length=30)


class ExternalStatusParams(_Strict):
    id: Id


class RequestListParams(_Strict):
    project_id: Id
    ticket_id: Id | None = None
    states: list[RequestState] | None = None


class RequestListResult(_Strict):
    requests: list[Request]


class RequestConfirmParams(_Strict):
    id: Id
    start: bool


class RequestConfirmResult(_Strict):
    ticket_id: Id | None = None     # null when confirming a checks request


class RequestDiscardParams(_Strict):
    id: Id


class RequestDiscardResult(_Strict):
    pass


# --- errors (3.2) ------------------------------------------------------------

class EmptyErrorData(_Strict):
    pass


class InternalErrorData(_Strict):
    log_id: str


class InvalidParamsErrorData(_Strict):
    issues: list[Issue]


class NotFoundErrorData(_Strict):
    what: str
    id: str


class BadStateErrorData(_Strict):
    state: str
    allowed: list[str]


class ConflictErrorData(_Strict):
    hash: Sha | None = None        # the current document version or the ready merge sha


class InvalidDocumentErrorData(_Strict):
    issues: list[Issue]


class InUseErrorData(_Strict):
    by: list[str]


class RepoErrorData(_Strict):
    reason: RepoErrorReason
    detail: str | None = None


class KeysErrorData(_Strict):
    reason: KeysErrorReason


class MergeErrorData(_Strict):
    reason: MergeReason
    files: list[str] | None = None
    path: str | None = None
    command: str | None = None
    saved: str | None = None            # the ref with the uncommitted changes, when the files may be half written
    branches: list[BranchRefusal] | None = None


class PinnedErrorData(_Strict):
    paths: list[str]


class LimitErrorData(_Strict):
    what: str


@dataclass(frozen=True)
class ErrorSpec:
    code: int
    data: type[BaseModel]


ERRORS: dict[str, ErrorSpec] = {
    "PARSE": ErrorSpec(-32700, EmptyErrorData),
    "INVALID_REQUEST": ErrorSpec(-32600, EmptyErrorData),
    "UNKNOWN_METHOD": ErrorSpec(-32601, EmptyErrorData),
    "INTERNAL": ErrorSpec(-32603, InternalErrorData),
    "INVALID_PARAMS": ErrorSpec(-32602, InvalidParamsErrorData),
    "HELLO_REQUIRED": ErrorSpec(-32001, EmptyErrorData),
    "NOT_FOUND": ErrorSpec(-32002, NotFoundErrorData),
    "BAD_STATE": ErrorSpec(-32003, BadStateErrorData),
    "CONFLICT": ErrorSpec(-32004, ConflictErrorData),
    "INVALID_DOCUMENT": ErrorSpec(-32005, InvalidDocumentErrorData),
    "IN_USE": ErrorSpec(-32006, InUseErrorData),
    "REPO": ErrorSpec(-32007, RepoErrorData),
    "KEYS": ErrorSpec(-32008, KeysErrorData),
    "MERGE": ErrorSpec(-32009, MergeErrorData),
    "PINNED": ErrorSpec(-32010, PinnedErrorData),
    "LIMIT": ErrorSpec(-32011, LimitErrorData),
}
ERROR_CODES: dict[str, int] = {kind: spec.code for kind, spec in ERRORS.items()}
ErrorKind = Literal[
    "PARSE", "INVALID_REQUEST", "UNKNOWN_METHOD", "INTERNAL", "INVALID_PARAMS",
    "HELLO_REQUIRED", "NOT_FOUND", "BAD_STATE", "CONFLICT", "INVALID_DOCUMENT",
    "IN_USE", "REPO", "KEYS", "MERGE", "PINNED", "LIMIT",
]


# --- events (2.3) ------------------------------------------------------------

class TicketEventData(_Loose):
    """Existing ticket events keep their unchanged, free-form data."""


class StageEventData(_Strict):
    node: str
    round: int


class ToolEventData(_Strict):
    name: str
    args: dict[str, Any]
    ok: bool
    note: str | None = None
    result: str
    ms: int | float = Field(ge=0)


class TextEventData(_Strict):
    text: str


class UsageEventData(_Strict):
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class ChecksEventData(_Strict):
    passed: bool
    exit_code: int
    timed_out: bool
    commands: list[str]
    output: str


class ChangeEventData(_Strict):
    id: int
    state: ChangeState
    effect: ChangeEffect | None = None
    new_ticket_id: Id | None = None


class ReloadEventData(_Strict):
    id: Id | None = None
    action: str


class ProjectEventData(ReloadEventData):
    pass


class DocumentEventData(ReloadEventData):
    pass


class SettingsEventData(ReloadEventData):
    pass


class JobEventData(_Strict):
    id: Id
    kind: JobKind
    state: JobState


class ChatEventData(_Strict):
    thread_id: Id
    message_id: int | None = None


class MergeEventData(_Strict):
    ticket_id: Id
    state: MergeState


class TryEventData(_Strict):
    state: str
    exit_code: int | None = None
    output: str | None = None


class RunModelEventData(_Strict):
    model: str


class NoticeEventData(_Strict):
    level: Literal["info", "attention", "error"]
    code: NoticeCode
    params: dict[str, str]
    language: Literal["es", "en"] = "es"


class TurnContinuedEventData(_Strict):
    role: str
    session_id: str
    continuation: int = Field(ge=1)


EVENT_DATA: dict[str, type[BaseModel]] = {
    "created": TicketEventData,
    "claimed": TicketEventData,
    "needs_you": TicketEventData,
    "answered": TicketEventData,
    "released": TicketEventData,
    "done": TicketEventData,
    "failed": TicketEventData,
    "cancelled": TicketEventData,
    "split": TicketEventData,
    "split_requested": TicketEventData,
    "cancel_requested": TicketEventData,
    "new_generation": TicketEventData,
    "secured": TicketEventData,
    "secure_error": TicketEventData,
    "cleanup_error": TicketEventData,
    "retried": TicketEventData,
    "priority": TicketEventData,
    "started": TicketEventData,
    "interrupted": TicketEventData,
    "warning": TicketEventData,
    "stage": StageEventData,
    "run_started": Run,
    "run_finished": Run,
    "run_model": RunModelEventData,
    "tool": ToolEventData,
    "text": TextEventData,
    "usage": UsageEventData,
    "checks": ChecksEventData,
    "change": ChangeEventData,
    "project": ProjectEventData,
    "document": DocumentEventData,
    "settings": SettingsEventData,
    "job": JobEventData,
    "chat": ChatEventData,
    "merge": MergeEventData,
    "try": TryEventData,
    "notice": NoticeEventData,
    "turn_continued": TurnContinuedEventData,
}


# --- templates (3.6) ---------------------------------------------------------

TEMPLATE_FIELDS: dict[str, dict[str, Any]] = {
    "feature": {
        "kind": "work",
        "fields": {
            "description": {"type": "text", "required": True},
            "acceptance": {"type": "list", "required": False},
            "motivation": {"type": "text", "required": False},
            "context": {"type": "text", "required": False},
        },
    },
    "bug": {
        "kind": "work",
        "fields": {
            "description": {"type": "text", "required": True},
            "actual": {"type": "text", "required": True},
            "expected": {"type": "text", "required": True},
            "steps": {"type": "text", "required": False},
            "acceptance": {"type": "list", "required": False},
            "context": {"type": "text", "required": False},
        },
    },
    "refactor": {
        "kind": "work",
        "fields": {
            "description": {"type": "text", "required": True},
            "target": {"type": "text", "required": True},
            "motivation": {"type": "text", "required": True},
            "acceptance": {"type": "list", "required": False},
            "context": {"type": "text", "required": False},
        },
    },
    "research": {
        "kind": "research",
        "fields": {
            "description": {"type": "text", "required": True},
            "question": {"type": "text", "required": True},
            "hypotheses": {"type": "list", "required": False},
            "scope": {"type": "text", "required": False},
            "motivation": {"type": "text", "required": False},
            "context": {"type": "text", "required": False},
        },
    },
    "free": {
        "kind": "work",
        "fields": {
            "description": {"type": "text", "required": False},
        },
    },
}


# --- methods (3.1) -----------------------------------------------------------

@dataclass(frozen=True)
class Method:
    params: type[BaseModel]
    result: type[BaseModel]
    errors: tuple[str, ...]
    mutates: bool


METHODS: dict[str, Method] = {
    "system.hello": Method(SystemHelloParams, SystemHelloResult, (), False),
    "system.status": Method(SystemStatusParams, SystemStatusResult, (), False),
    "system.doctor": Method(SystemDoctorParams, SystemDoctorResult, (), False),
    "system.path": Method(SystemPathParams, SystemPathResult, ("NOT_FOUND",), False),
    "settings.get": Method(SettingsGetParams, SettingsResult, (), False),
    "settings.set": Method(
        SettingsSetParams, SettingsSetResult,
        ("CONFLICT", "INVALID_DOCUMENT", "PINNED"), True,
    ),
    "language.get": Method(LanguageGetParams, LanguageResult, (), False),
    "language.set": Method(LanguageSetParams, LanguageSetResult, (), True),
    "project.probe": Method(ProjectProbeParams, ProjectProbeResult, ("REPO",), False),
    "project.list": Method(ProjectListParams, ProjectListResult, (), False),
    "project.add": Method(
        ProjectAddParams, ProjectAddResult, ("REPO", "INVALID_DOCUMENT"), True,
    ),
    "project.create": Method(
        ProjectCreateParams, ProjectAddResult, ("REPO", "INVALID_DOCUMENT"), True,
    ),
    "project.update": Method(
        ProjectUpdateParams, ProjectUpdateResult,
        ("CONFLICT", "INVALID_DOCUMENT", "REPO", "BAD_STATE"), True,
    ),
    "project.remove": Method(
        ProjectRemoveParams, ProjectRemoveResult, ("BAD_STATE",), True,
    ),
    "project.pause": Method(ProjectPauseParams, ProjectPauseResult, (), True),
    "ticket.list": Method(TicketListParams, TicketListResult, (), False),
    "ticket.get": Method(TicketGetParams, TicketGetResult, (), False),
    "ticket.preflight": Method(
        TicketPreflightParams, TicketPreflightResult,
        ("LIMIT", "INVALID_PARAMS"), True,
    ),
    "ticket.create": Method(
        TicketCreateParams, TicketCreateResult, ("INVALID_PARAMS",), True,
    ),
    "ticket.update": Method(TicketUpdateParams, TicketUpdateResult, ("BAD_STATE",), True),
    "ticket.start": Method(TicketStartParams, TicketStartResult, ("BAD_STATE",), True),
    "ticket.interrupt": Method(
        TicketInterruptParams, TicketInterruptResult, ("BAD_STATE",), True,
    ),
    "ticket.change": Method(TicketChangeParams, TicketChangeResult, ("BAD_STATE",), True),
    "ticket.answer": Method(
        TicketAnswerParams, TicketAnswerResult, ("BAD_STATE", "CONFLICT"), True,
    ),
    "ticket.fix": Method(
        TicketFixParams, TicketFixResult, ("BAD_STATE", "CONFLICT", "INVALID_DOCUMENT"), True,
    ),
    "ticket.diagnose": Method(
        TicketDiagnoseParams, TicketDiagnoseResult, ("BAD_STATE", "CONFLICT"), True,
    ),
    "ticket.approve": Method(
        TicketApproveParams, TicketApproveResult, ("BAD_STATE", "CONFLICT"), True,
    ),
    "ticket.reject": Method(
        TicketRejectParams, TicketRejectResult, ("BAD_STATE", "CONFLICT"), True,
    ),
    "ticket.cancel": Method(TicketCancelParams, TicketCancelResult, ("BAD_STATE",), True),
    "ticket.retry": Method(TicketRetryParams, TicketRetryResult, ("BAD_STATE",), True),
    "ticket.priority": Method(
        TicketPriorityParams, TicketPriorityResult, ("BAD_STATE",), True,
    ),
    "ticket.diff": Method(TicketDiffParams, TicketDiffResult, ("NOT_FOUND",), False),
    "ticket.try": Method(
        TicketTryParams, TicketTryResult, ("BAD_STATE", "LIMIT"), True,
    ),
    "ticket.try_stop": Method(TicketTryStopParams, TicketTryStopResult, (), True),
    "run.get": Method(RunGetParams, RunGetResult, (), False),
    "event.list": Method(EventListParams, EventListResult, (), False),
    "event.subscribe": Method(EventSubscribeParams, EventSubscribeResult, (), False),
    "event.unsubscribe": Method(
        EventUnsubscribeParams, EventUnsubscribeResult, (), False,
    ),
    "pipeline.list": Method(PipelineListParams, PipelineListResult, (), False),
    "pipeline.get": Method(PipelineGetParams, PipelineGetResult, ("NOT_FOUND",), False),
    "pipeline.validate": Method(
        PipelineValidateParams, PipelineValidateResult, (), False,
    ),
    "pipeline.save": Method(
        PipelineSaveParams, PipelineSaveResult,
        ("CONFLICT", "INVALID_DOCUMENT"), True,
    ),
    "pipeline.delete": Method(PipelineDeleteParams, PipelineDeleteResult, ("IN_USE",), True),
    "pipeline.set_default": Method(
        PipelineSetDefaultParams, PipelineSetDefaultResult, ("INVALID_DOCUMENT",), True,
    ),
    "agent.list": Method(AgentListParams, AgentListResult, (), False),
    "agent.get": Method(AgentGetParams, AgentGetResult, ("NOT_FOUND",), False),
    "agent.instructions": Method(
        AgentInstructionsParams, AgentInstructionsResult, ("NOT_FOUND",), False,
    ),
    "agent.save": Method(
        AgentSaveParams, AgentSaveResult, ("CONFLICT", "INVALID_DOCUMENT"), True,
    ),
    "agent.delete": Method(AgentDeleteParams, AgentDeleteResult, ("IN_USE",), True),
    "skill.list": Method(SkillListParams, SkillListResult, (), False),
    "skill.get": Method(SkillGetParams, SkillGetResult, (), False),
    "skill.delete": Method(SkillDeleteParams, SkillDeleteResult, ("IN_USE",), True),
    "export.get": Method(ExportGetParams, ExportGetResult, (), False),
    "import.preview": Method(
        ImportPreviewParams, ImportPreviewResult, ("INVALID_DOCUMENT",), False,
    ),
    "import.apply": Method(ImportApplyParams, ImportApplyResult, ("CONFLICT",), True),
    "provider.list": Method(ProviderListParams, ProviderListResult, (), False),
    "provider.models": Method(
        ProviderModelsParams, ProviderModelsResult, ("NOT_FOUND",), False,
    ),
    "provider.usage": Method(
        ProviderUsageParams, ProviderUsageResult, ("NOT_FOUND",), False,
    ),
    "provider.save": Method(
        ProviderSaveParams, ProviderSaveResult, ("PINNED", "INVALID_DOCUMENT"), True,
    ),
    "provider.remove": Method(
        ProviderRemoveParams, ProviderRemoveResult, ("IN_USE", "PINNED"), True,
    ),
    "key.set": Method(KeySetParams, KeySetResult, ("KEYS",), True),
    "key.clear": Method(KeyClearParams, KeyClearResult, ("KEYS",), True),
    "chat.threads": Method(ChatThreadsParams, ChatThreadsResult, (), False),
    "chat.create": Method(ChatCreateParams, ChatCreateResult, (), True),
    "chat.archive": Method(ChatArchiveParams, ChatArchiveResult, (), True),
    "chat.set_model": Method(ChatSetModelParams, ChatSetModelResult, ("NOT_FOUND", "INVALID_PARAMS"), True),
    "chat.messages": Method(ChatMessagesParams, ChatMessagesResult, (), False),
    "chat.send": Method(ChatSendParams, ChatSendResult, ("BAD_STATE",), True),
    "job.get": Method(JobGetParams, JobGetResult, (), False),
    "job.cancel": Method(JobCancelParams, JobCancelResult, (), True),
    "proposal.confirm": Method(
        ProposalConfirmParams, ProposalConfirmResult,
        ("BAD_STATE", "INVALID_PARAMS", "CONFLICT", "MERGE", "INVALID_DOCUMENT", "REPO", "NOT_FOUND"), True,
    ),
    "proposal.dismiss": Method(
        ProposalDismissParams, ProposalDismissResult, (), True,
    ),
    "merge.status": Method(MergeStatusParams, MergeStatusResult, (), False),
    "merge.prepare": Method(
        MergePrepareParams, MergePrepareResult, ("MERGE", "BAD_STATE"), True,
    ),
    "merge.apply": Method(
        MergeApplyParams, MergeApplyResult,
        ("MERGE", "BAD_STATE", "CONFLICT"), True,
    ),
    "merge.join": Method(
        MergeJoinParams, MergeJoinResult, ("MERGE", "BAD_STATE", "CONFLICT"), True,
    ),
    "merge.discard": Method(
        MergeDiscardParams, MergeDiscardResult, ("BAD_STATE",), True,
    ),
    "branch.list": Method(
        BranchListParams, BranchListResult, ("BAD_STATE", "LIMIT"), False,
    ),
    "branch_merge.list": Method(
        BranchMergeListParams, BranchMergeListResult, (), False,
    ),
    "branch_merge.get": Method(
        BranchMergeGetParams, BranchMergeGetResult, ("BAD_STATE",), False,
    ),
    "branch_merge.create": Method(
        BranchMergeCreateParams, BranchMergeCreateResult, ("MERGE", "BAD_STATE", "CONFLICT"), True,
    ),
    "branch_merge.renew": Method(
        BranchMergeRenewParams, BranchMergeRenewResult, ("MERGE", "BAD_STATE"), True,
    ),
    "branch_merge.apply": Method(
        BranchMergeApplyParams, BranchMergeApplyResult,
        ("MERGE", "BAD_STATE", "CONFLICT"), True,
    ),
    "branch_merge.discard": Method(
        BranchMergeDiscardParams, BranchMergeDiscardResult, ("BAD_STATE",), True,
    ),
    "external.projects": Method(
        ExternalProjectsParams, ExternalProjectsResult, (), False,
    ),
    "external.create": Method(
        ExternalCreateParams, ExternalStatus,
        ("INVALID_PARAMS", "NOT_FOUND", "LIMIT"), True,
    ),
    "external.change": Method(
        ExternalChangeParams, ExternalStatus,
        ("INVALID_PARAMS", "NOT_FOUND", "BAD_STATE", "LIMIT"), True,
    ),
    "external.checks": Method(
        ExternalChecksParams, ExternalStatus,
        ("INVALID_PARAMS", "NOT_FOUND", "LIMIT", "INVALID_DOCUMENT"), True,
    ),
    "external.status": Method(
        ExternalStatusParams, ExternalStatus, ("NOT_FOUND",), False,
    ),
    "request.list": Method(RequestListParams, RequestListResult, ("NOT_FOUND",), False),
    "request.confirm": Method(
        RequestConfirmParams, RequestConfirmResult,
        ("NOT_FOUND", "BAD_STATE", "INVALID_PARAMS", "CONFLICT", "INVALID_DOCUMENT"), True,
    ),
    "request.discard": Method(
        RequestDiscardParams, RequestDiscardResult, ("NOT_FOUND", "BAD_STATE"), True,
    ),
}


# --- schema document ---------------------------------------------------------

def _all_models() -> list[type[BaseModel]]:
    models: dict[str, type[BaseModel]] = {}
    for value in globals().values():
        if (
            isinstance(value, type)
            and issubclass(value, BaseModel)
            and value.__module__ == __name__
            and not value.__name__.startswith("_")
        ):
            models[value.__name__] = value
    return [models[name] for name in sorted(models)]


def _definitions() -> dict[str, dict[str, Any]]:
    defs: dict[str, dict[str, Any]] = {}
    for model in _all_models():
        raw = model.model_json_schema(ref_template="#/$defs/{model}")
        nested = raw.pop("$defs", {})
        defs[model.__name__] = raw
        for name, schema in nested.items():
            defs.setdefault(name, schema)
    return {name: defs[name] for name in sorted(defs)}


def schema_document() -> dict[str, Any]:
    defs = _definitions()
    methods: dict[str, Any] = {}
    for name in sorted(METHODS):
        method = METHODS[name]
        methods[name] = {
            "params": {"$ref": f"#/$defs/{method.params.__name__}"},
            "result": {"$ref": f"#/$defs/{method.result.__name__}"},
            "errors": list(method.errors),
            "mutates": method.mutates,
        }
    events = {
        kind: {"$ref": f"#/$defs/{EVENT_DATA[kind].__name__}"}
        for kind in sorted(EVENT_DATA)
    }
    errors = {
        kind: {"code": ERRORS[kind].code, "data": {"$ref": f"#/$defs/{ERRORS[kind].data.__name__}"}}
        for kind in sorted(ERRORS)
    }
    return {
        "methods": methods,
        "events": events,
        "errors": errors,
        "template_fields": TEMPLATE_FIELDS,
        "$defs": defs,
    }


def schema_json() -> str:
    return json.dumps(schema_document(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def methods_allowlist() -> list[str]:
    return sorted(METHODS)


def write_generated(root: Path = Path("ui")) -> list[Path]:
    from . import tsgen

    doc = schema_document()
    root = Path(root)
    schema_path = root / "src" / "api" / "schema.gen.json"
    types_path = root / "src" / "api" / "types.gen.ts"
    methods_path = root / "src-tauri" / "methods.gen.json"
    for path in (schema_path, types_path, methods_path):
        path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.write_text(
        json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    types_path.write_text(tsgen.generate(doc), encoding="utf-8")
    methods_path.write_text(
        json.dumps(methods_allowlist(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return [schema_path, types_path, methods_path]


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m factory_graph.api.schema")
    parser.add_argument(
        "--gen", nargs="?", const="ui", metavar="ROOT",
        help="write the generated UI and bridge files under ROOT (default: ui)",
    )
    args = parser.parse_args(argv)
    if args.gen is not None:
        for path in write_generated(Path(args.gen)):
            print(path)
        return 0
    sys.stdout.write(schema_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
