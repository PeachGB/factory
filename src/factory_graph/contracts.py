"""Contracts shared by every module. The graph depends only on this file and on
the ports below (Harness, Workspace, FollowUps, Checks); implementations are
wired together in one place (app.py).

Nothing here may import langgraph, a model SDK, or another factory_graph module.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Mapping, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


# --- harness ---------------------------------------------------------------

class Access(StrEnum):
    """What a role may do in the worktree. Enforced by the harness, not by the prompt."""
    READ = "read"      # read/search/diff only; no commands, no writes
    VERIFY = "verify"  # READ + commands whose writes are discarded
    WRITE = "write"    # VERIFY + file edits and commands that change the worktree


class Output(StrEnum):
    """The structured output a role must finish with."""
    REPORT = "report"
    PLAN = "plan"
    VERDICT = "verdict"
    REPLY = "reply"
    PREFLIGHT = "preflight"
    DIAGNOSIS = "diagnosis"
    SPLIT = "split"
    ADVICE = "advice"


class Status(StrEnum):
    OK = "ok"
    FAILED = "failed"    # ran and could not produce a valid result; retrying on another model is not implied
    LIMIT = "limit"      # this model/provider is unavailable now (usage limit, billing, outage, no key)
    TIMEOUT = "timeout"
    TURNS = "turns"      # reached max_turns with no valid finishing output; not wall clock, not the provider, not a bad result


@dataclass(frozen=True)
class ModelRef:
    provider: str            # a key of [providers] in the config
    model: str               # the exact id sent to that provider
    effort: str | None = None

    def __str__(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass(frozen=True)
class RoleRequest:
    ticket_id: str
    role: str
    instructions: str        # team contract + role prompt (trusted)
    task: str                # ticket text, plan, feedback (untrusted data)
    cwd: Path                # the ticket's worktree
    access: Access
    output: Output
    session_id: str          # chosen by the caller and stable across a crash: running the same id again
                             # must continue (or return) that session, never start a second one
    model: ModelRef
    timeout_s: int = 3600
    max_turns: int = 150


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0


@dataclass(frozen=True)
class RoleResult:
    status: Status
    text: str = ""
    output: dict[str, Any] | None = None   # validated Plan / Verdict / Report as a plain dict; only when OK
    session_id: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""                        # the model that actually answered
    error: str | None = None               # already redacted
    permanent: bool = False                # only with LIMIT: waiting cannot help, the user has to act
                                           # (no key, no login, refused credentials, unknown model)
    handovers: tuple[str, ...] = ()        # "anthropic/claude-opus-5-6 -> opencode-go/glm-5.3: <reason>"


@dataclass(frozen=True)
class Progress:
    """One advisory progress event from a harness."""
    session_id: str
    kind: Literal["tool", "text", "usage", "model", "tree"]
    data: Mapping[str, Any]


@dataclass(frozen=True)
class Capabilities:
    enforces_access: bool    # the harness itself blocks writes for READ/VERIFY
    sandboxed: bool          # commands run in an OS sandbox
    resume: bool
    usage: bool
    max_access: Access = Access.WRITE   # the highest access this harness supports


@runtime_checkable
class Harness(Protocol):
    """Run one role on one task in one directory. The only thing graph nodes know about agents."""
    name: str

    def capabilities(self) -> Capabilities: ...

    def run(self, request: RoleRequest) -> RoleResult:
        """Never raises for model/tool/provider trouble: that is a RoleResult status."""
        ...


# --- structured outputs (strict: unknown keys or missing fields are invalid) --

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


OptionalRole = Literal["product", "architect", "design", "qa", "security", "release"]


class FollowUp(_Strict):
    """Work outside this ticket's scope. The graph queues it; roles have no queue access."""
    title: str = Field(min_length=1, max_length=200)
    details: str


class SplitRequest(_Strict):
    """The lead's judgement that this ticket cannot be landed in one run."""
    reason: str = Field(min_length=1, max_length=4000)


class Plan(_Strict):
    summary: str = Field(min_length=1)
    split: SplitRequest | None = None
    acceptance_criteria: list[str] | None = None      # required unless split is set
    roles: list[OptionalRole] = []
    build_task: str | None = None                     # required unless split is set
    commit_message: str | None = None                 # required unless split is set
    question: str | None = None            # set only when a human decision is needed first
    follow_ups: list[FollowUp] = Field(default_factory=list, max_length=5)
    assumptions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _plan_or_split(self) -> "Plan":
        if self.split is not None:
            if any((self.acceptance_criteria, self.build_task, self.commit_message,
                    self.question, self.follow_ups)):
                raise ValueError(
                    "a split plan must not carry build_task, acceptance_criteria, "
                    "commit_message, question or follow_ups"
                )
        else:
            for name in ("acceptance_criteria", "build_task", "commit_message"):
                if not getattr(self, name):
                    raise ValueError(f"missing {name} without a split")
        return self

    @model_serializer(mode="wrap")
    def _drop_empty_assumptions(self, handler, info):
        # Keep old plan payloads stable when the new optional field is empty.
        data = handler(self)
        if isinstance(data, dict):
            if self.split is not None:
                for key in (
                    "acceptance_criteria", "roles", "build_task", "commit_message",
                    "question", "follow_ups", "assumptions",
                ):
                    if not data.get(key):
                        data.pop(key, None)
            else:
                data.pop("split", None)
                if not self.assumptions:
                    data.pop("assumptions", None)
        return data


class Finding(_Strict):
    severity: Literal["blocker", "major", "minor"]
    where: str
    problem: str = Field(min_length=1)
    fix: str


class Verdict(_Strict):
    verdict: Literal["accept", "reject"]
    summary: str = Field(min_length=1)
    findings: list[Finding]
    checks_run: list[str]
    follow_ups: list[FollowUp] = Field(default_factory=list, max_length=5)

    def is_accept(self) -> bool:
        """Accept only when it says so and nothing it reports contradicts it."""
        return self.verdict == "accept" and not any(f.severity in ("blocker", "major") for f in self.findings)


class TooBig(_Strict):
    why: str = Field(min_length=1, max_length=2000)
    parts: list[str] = Field(default_factory=list, max_length=8)


class Report(_Strict):
    summary: str = Field(min_length=1)
    files_changed: list[str]
    checks_run: list[str]
    risks: list[str]
    follow_ups: list[FollowUp] = Field(default_factory=list, max_length=5)
    too_big: TooBig | None = None       # only from an agent that writes code, before it changes a file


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


ProposalKind = Literal[
    "ticket.create", "ticket.change", "ticket.start",
    "ticket.cancel", "ticket.retry", "ticket.priority",
    "ticket.interrupt", "ticket.answer", "ticket.reject",
    "branch_merge.create", "branch_merge.renew", "branch_merge.discard",
    "merge.prepare", "merge.discard",
    "project.update", "project.pause", "project.remove",
    "chat.set_model", "open",
]


class ReplyProposal(_Strict):
    kind: ProposalKind
    params_json: str


class Reply(_Strict):
    text: str = Field(min_length=1)
    proposals: list[ReplyProposal] = Field(default_factory=list, max_length=5)


class Diagnosis(_Strict):
    """Why a ticket stopped and what would let it go on. rescue.py decides what of it can be offered."""
    what: str = Field(min_length=1, max_length=600)
    why: str = Field(min_length=1, max_length=2000)
    dependencies: bool = False                                     # they have to be downloaded first
    tool: str | None = Field(default=None, max_length=64)          # a program the checks need and do not find
    checks: list[str] | None = Field(default=None, max_length=10)  # other checks, instead of all the current ones
    checks_note: str | None = Field(default=None, max_length=600)  # what the other checks no longer test
    timeout_s: int | None = Field(default=None, ge=10, le=7200)
    guidance: str | None = Field(default=None, max_length=4000)    # for the agent that writes the code
    already_done: bool = False                                     # nothing to change: the project has it


class Advice(_Strict):
    """What to do with an agent that seems stuck while it works. watch.py acts on it."""
    decision: Literal["wait", "cut", "ask"]
    summary: str = Field(min_length=1, max_length=600)
    guidance: str | None = Field(default=None, max_length=2000)    # for the agent that seems stuck


class SubticketSpec(_Strict):
    title: str = Field(min_length=1, max_length=200)
    details: str = Field(min_length=1)
    acceptance: list[str] = Field(min_length=1, max_length=20)


class Split(_Strict):
    reason: str = Field(min_length=1, max_length=4000)
    subtickets: list[SubticketSpec] = Field(min_length=1, max_length=40)     # the engine applies the real limit
    checks: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(default_factory=list, max_length=5)


OUTPUT_MODELS: dict[Output, type[_Strict]] = {
    Output.PLAN: Plan,
    Output.VERDICT: Verdict,
    Output.REPORT: Report,
    Output.REPLY: Reply,
    Output.PREFLIGHT: Preflight,
    Output.DIAGNOSIS: Diagnosis,
    Output.ADVICE: Advice,
    Output.SPLIT: Split,
}


# --- git workspace -----------------------------------------------------------

@dataclass(frozen=True)
class WorkspaceInfo:
    path: Path
    branch: str
    base_sha: str


@dataclass(frozen=True)
class MergeResult:
    status: Literal["up_to_date", "merged", "conflict"]
    files: tuple[str, ...] = ()            # conflicted files
    detail: str = ""                       # e.g. the ref where discarded edits were saved
    kinds: tuple[str, ...] = ()            # what kind of conflict, one per file; () when not known
    unmarked: int = 0                      # the first files: no markers in them, so nothing else would tell of them


def shown(name: str) -> str:
    """A file or branch name as text that survives JSON and a checkpoint: other bytes become \\xNN."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


MERGE_FILES_MAX = 200                      # files named in a question or a prompt; the total goes with them


@dataclass(frozen=True)
class MergeStep:
    """One branch that a stepwise merge ticket has to bring in next."""
    kind: Literal["source", "destination"]
    index: int                             # 1-based place in the user's list; total + 1 for the destination
    total: int
    branch: str
    sha: str
    plan: Mapping[str, Any]                # replaces state["plan"] while this step runs

    def public(self, files: Sequence[str] = ()) -> dict[str, Any]:
        """What the state, the questions and the app see."""
        return {
            "kind": self.kind, "index": self.index, "total": self.total, "branch": self.branch, "sha": self.sha,
            "files": [shown(f) for f in files[:MERGE_FILES_MAX]],
        }


@dataclass(frozen=True)
class IntegrationResult:
    status: Literal["integrated", "moved", "blocked"]
    sha: str | None = None
    detail: str = ""
    base: str | None = None                # integration tip before the update


@dataclass(frozen=True)
class DiffResult:
    """Everything the ticket would land, against its merge base with the integration branch."""
    files: tuple[str, ...]                 # every changed path, never truncated; empty means "no changes"
    text: str
    truncated: bool = False


class WorkspaceError(Exception):
    """The workspace is not safe or not in the expected state. Never means success."""


class WorktreeRepairable(WorkspaceError):
    """The build role can fix this in the worktree: conflict markers left, a filter= attribute, ..."""


class MergeStepError(WorkspaceError):
    """The factory cannot merge this branch on its own. Says which one and which files."""

    def __init__(self, message: str, step: MergeStep, files: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.step = step.public(files)


class Workspace(Protocol):
    """One worktree and branch per ticket. Every method is idempotent: a node may re-run after a crash."""

    def prepare(self, ticket_id: str, title: str, repo: Path) -> WorkspaceInfo: ...
    def snapshot(self, ws: WorkspaceInfo) -> str:
        """Tree hash of everything that would be committed now."""
        ...
    def diff(self, ws: WorkspaceInfo, path: str | None = None, max_chars: int = 200_000) -> DiffResult:
        """Merge base -> current snapshot, untracked files included, attributes ignored; optionally one path."""
        ...
    def export(self, ws: WorkspaceInfo, tree: str) -> AbstractContextManager[Path]:
        """A throwaway directory holding exactly that tree: no .git, no ignored files."""
        ...
    def commit(self, ws: WorkspaceInfo, message: str, expected_tree: str) -> str:
        """Commit exactly expected_tree (concluding a pending merge); WorkspaceError if the tree differs."""
        ...
    def secure(self, ws: WorkspaceInfo) -> tuple[str, ...]:
        """Move every nested .git out of the worktree into the state directory, never following links, so
        that running git at the worktree's root by hand cannot start a program a model left behind. Returns what was moved,
        relative to the worktree. The other methods do this themselves before they run git."""
        ...
    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        """Like secure, from the stored workspace record without prepare; for a crashed ticket or a
        failed prepare. Returns () when this state directory has no prepared worktree for the ticket."""
        ...
    def abort_merge(self, ws: WorkspaceInfo) -> tuple[str, ...] | None:
        """Drop a pending merge and return to the ticket branch's last commit. No pending merge: do nothing.
        Returns paths git skipped or could not read on the first add, else None. Skipped paths may
        remain in the worktree; tracked ones may be reset, with any saved text in the discarded ref."""
        ...
    def merge_integration(self, ws: WorkspaceInfo) -> MergeResult:
        """Merge the integration branch into the ticket branch. On conflict, leave the markers to resolve."""
        ...
    def integrate(self, ws: WorkspaceInfo) -> IntegrationResult:
        """Fast-forward the integration branch to the ticket branch with a compare-and-swap."""
        ...
    def is_integrated(self, ws: WorkspaceInfo, sha: str) -> bool:
        """Is that commit (from IntegrationResult) in the integration branch? Works after cleanup."""
        ...
    def cleanup(self, ws: WorkspaceInfo, sha: str) -> None:
        """Remove worktree and branch, only when sha is integrated and the branch holds nothing newer."""
        ...
    def drop_unchanged(self, ws: WorkspaceInfo) -> None:
        """Remove worktree and branch only when HEAD did not move and nothing changed; else WorkspaceError."""
        ...


# --- checks and follow-ups -----------------------------------------------------

@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None      # None when it timed out or could not start
    output: str                # stdout+stderr, truncated and redacted
    timed_out: bool = False
    error: str | None = None   # why it could not start (e.g. no sandbox available)


class Checks(Protocol):
    def run(self, command: str, cwd: Path, access: Access, timeout_s: int) -> CommandResult: ...
    # With HarnessDeps.watch, the one of HarnessDeps also takes `on_output`, a function that gets the output as it comes.


class FollowUps(Protocol):
    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        """Add a ticket once per (parent_id, key); returns its id. ValueError when over a limit."""
        ...


class Subtickets(Protocol):
    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        """Add one subticket once per (parent_id, key); returns its id.
        ValueError when over a limit."""
        ...


class NullSubtickets:
    def add(self, parent_id: str, key: str, title: str, details: str) -> str:
        raise ValueError("subtickets are not configured")


class RecorderPort(Protocol):
    """Run records and events. Errors are logged and swallowed by the implementation."""

    def run_started(
        self, *, key: str, ticket_id: str, generation: int, node: str,
        agent: str | None, role: str | None, round: int, tree: str | None,
    ) -> int: ...

    def run_finished(
        self, key: str, *, state: str, model: str | None = None,
        handovers: Sequence[str] = (), output: Mapping[str, Any] | None = None,
        error: str | None = None, usage: Any = None,
    ) -> None: ...

    def event(
        self, kind: str, data: dict[str, Any], *, ticket_id: str | None = None,
        project_id: str | None = None, run_id: int | None = None,
    ) -> None: ...


class NullRecorder:
    def run_started(
        self, *, key: str, ticket_id: str, generation: int, node: str,
        agent: str | None, role: str | None, round: int, tree: str | None,
    ) -> int:
        return 0

    def run_finished(
        self, key: str, *, state: str, model: str | None = None,
        handovers: Sequence[str] = (), output: Mapping[str, Any] | None = None,
        error: str | None = None, usage: Any = None,
    ) -> None:
        return None

    def event(
        self, kind: str, data: dict[str, Any], *, ticket_id: str | None = None,
        project_id: str | None = None, run_id: int | None = None,
    ) -> None:
        return None

    def interrupt_running(self, ticket_id: str) -> None:
        return None

    def close(self) -> None:
        return None


class ChangesPort(Protocol):
    def pending(self, ticket_id: str) -> Sequence[Any]:
        """Changes not yet applied to this ticket, in order (each with `id` and `text`). Default returns ()."""
        ...

    def move(self, ticket_id: str, change: Any) -> None:
        """Turn a change that came too late into a ticket of its own. Idempotent."""
        ...


class NullChanges:
    def pending(self, ticket_id: str) -> tuple[Any, ...]:
        return ()

    def move(self, ticket_id: str, change: Any) -> None:
        return None


# --- what a harness factory receives ----------------------------------------------

def _no_progress(event: Progress) -> None:
    return None


class Watcher(Protocol):
    """watch.py. For roles that may write; None as the advice means go on."""
    def command(
        self, request: RoleRequest, command: str, recent: Sequence[str],
        run: Callable[[Callable[[bytes], None] | None], CommandResult],
    ) -> tuple[CommandResult, Advice | None]: ...
    def idle(self, request: RoleRequest, done: str) -> Advice | None: ...


def _no_tree(cwd: Path) -> str | None:
    return None


@dataclass(frozen=True)
class HarnessDeps:
    """Everything a harness may use. app.py builds it; a harness imports no other wiring."""
    state_dir: Path                          # private; the harness may keep sessions under state_dir/"sessions"
    secret: Callable[[str], str | None]      # value of a named API key, or None when it is not set
    redact: Callable[[str], str]
    diff: Callable[[Path, str | None], DiffResult]   # (worktree, optional path), computed on our side
    checks: Checks                           # the sandboxed command runner
    progress: Callable[[Progress], None] = _no_progress
    app_read: Callable[[Mapping[str, Any]], str] | None = None   # only the chat has it: reads the app, never writes
    tree: Callable[[Path], str | None] = _no_tree    # the worktree's content as one id; None when it cannot be told
    watch: Watcher | None = None             # looks at a write role that seems stuck


class HarnessFactory(Protocol):
    """`module:factory` in [harnesses]. Called once per provider that uses the harness."""
    def __call__(self, provider: str, settings: Mapping[str, Any], deps: HarnessDeps) -> Harness: ...
