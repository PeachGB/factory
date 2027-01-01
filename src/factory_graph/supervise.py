"""One ticket, one process: what the service starts (`factory-graph run --ticket ID --supervised`)."""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from . import config as config_module
from .api.schema import ProjectDoc
from .app import App, AppError
from .assignment import AssignmentError, assign
from .branchdesk import BranchDesk
from .branchmerge import BranchMergeWorkspace, opening_plan
from .contracts import WorkspaceError
from .docstore import DocStore, Invalid, NotFound
from .gitflow import GitWorkspace
from .integration import Integration
from .keys import default_stores
from .language import read_language
from .mergeflow import MergeDesk, MergeWorkspace, merge_plan
from .pipeline import InvalidPipeline
from .projects import ProjectStore
from .queue import Claim, StateError, TicketQueue
from .rescue import Rescue
from .worker import Terminated, Worker, signal_guard

RECORDED, NOT_CLAIMED, NOTHING_TO_CLAIM = 0, 1, 3


def _fail(message: str) -> int:
    print(f"factory-graph: {message}", file=sys.stderr, flush=True)
    return NOT_CLAIMED


def _hold(claim: Claim, state_dir: Path, queue: TicketQueue) -> None:
    """The user stopped this ticket while its worker was dying. Running it now would undo that."""
    try:
        GitWorkspace(state_dir).secure_ticket(claim.id)
    except Exception as exc:
        queue.add_event(claim.id, "secure_error", {"error": type(exc).__name__})
    current = queue.get(claim.id)
    try:
        if current is not None and current.cancel_requested:
            claim.cancelled()
        else:
            claim.release("interrupted")
    except StateError:
        pass


def _secure_crashed_ticket(queue: TicketQueue, state_dir: Path, ticket_id: str) -> None:
    """A supervised worker that hits the crash limit never owns a Claim; secure its worktree here."""
    take = getattr(queue, "take_crashed", None)
    clear = getattr(queue, "clear_crashed", None)
    if not callable(take) or not callable(clear):
        return
    try:
        pending = list(take())
    except Exception:
        return
    if ticket_id not in pending:
        return
    warning: str | None = None
    try:
        moved = GitWorkspace(state_dir).secure_ticket(ticket_id)
        if moved:
            queue.add_event(ticket_id, "secured", {"moved": list(moved)})
    except Exception as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        warning = f"The worktree may not be safe for git: {reason[:500]}. Do not run git there."
        try:
            queue.add_event(ticket_id, "secure_error", {"error": reason[:500]})
        except Exception:
            pass
    if warning:
        try:
            queue.add_warning(ticket_id, warning)
        except Exception:
            pass
    try:
        clear(ticket_id)
    except Exception:
        pass


def _needs_setup(claim: Claim, message: str) -> None:
    claim.needs_you({
        "interrupt_id": None,
        "kind": "setup",
        "question": f"This ticket cannot start: {message}. Fix it, then answer anything to try again.",
        "context": {"error": message},
    })


def run_ticket(
    ticket_id: str, *, config_path: str | None = None, state_dir: Path, harness: str | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    env = os.environ if env is None else env
    config = config_module.load(config_path, env)
    if config.sandbox.mode == "off":
        return _fail("a supervised worker needs the sandbox; sandbox.mode is off")
    queue = TicketQueue(
        state_dir, config.limits.followups_per_ticket, config.limits.followup_depth,
        crash_claims=config.limits.crash_claims,
        subtickets_per_split=config.limits.subtickets_per_split,
        tickets_per_plan=config.limits.tickets_per_plan,
        split_depth=config.limits.split_depth,
    )
    config_dir = config_module.resolve_config_path(config_path, env).parent
    docs = DocStore(config_dir, lambda: config)
    projects = ProjectStore(docs, queue)
    ticket = queue.get(ticket_id)
    if ticket is None or ticket.project_id is None:
        return _fail(f"no ticket {ticket_id} with a project")
    try:
        project = projects.get(ticket.project_id).doc
    except NotFound:
        return _fail(f"the project {ticket.project_id} does not exist")

    with signal_guard():
        try:
            with queue.project_lock(project.id):
                claim = queue.claim(ticket_id)
                if claim is None:
                    _secure_crashed_ticket(queue, state_dir, ticket.id)
                    return NOTHING_TO_CLAIM
                with claim:
                    try:
                        _run(claim, project, config, queue, docs, projects, state_dir, config_dir, harness, env)
                    except Terminated as exc:
                        try:
                            claim.release(exc.reason)
                        except StateError:
                            pass
        except BlockingIOError:
            return NOTHING_TO_CLAIM
        except Terminated:
            # Before the worker took over: leaving the claim put the ticket back.
            pass
    return RECORDED


def _run(
    claim: Claim, project: ProjectDoc, config: config_module.Config, queue: TicketQueue, docs: DocStore,
    projects: ProjectStore, state_dir: Path, config_dir: Path, harness: str | None, env: Mapping[str, str],
) -> None:
    ticket = claim.ticket
    if ticket.start == "hold":
        _hold(claim, state_dir, queue)
        return
    integration = Integration(state_dir, queue=queue)
    merge = queue.get_merge(ticket.id) if ticket.kind == "merge" else None
    branch_merge = queue.get_branch_merge(ticket.id) if ticket.kind == "merge" else None
    try:
        assignment = assign(ticket, project, config=config, queue=queue, docs=docs)
        if ticket.kind == "merge":
            if merge is not None:
                if merge.state != "preparing":
                    raise AssignmentError(f"its merge is {merge.state}, not preparing")
                workspace: GitWorkspace = MergeWorkspace(state_dir, merge)
            elif branch_merge is not None:
                if branch_merge.state != "preparing":
                    raise AssignmentError(f"its merge is {branch_merge.state}, not preparing")
                workspace = BranchMergeWorkspace(state_dir, branch_merge)
            else:
                raise AssignmentError("its merge does not exist any more")
        else:
            workspace = GitWorkspace(state_dir, project.integration_branch)
            if workspace.prepared(ticket.id) is None:
                integration.follow_target(project)      # start from what the user committed meanwhile
        app = App(
            assignment.config, state_dir, harness=harness, workspace=workspace, queue=queue, env=env,
            key_stores=default_stores(config_dir), prompts=assignment.prompts,
            rescue=lambda app: Rescue(
                project, state_dir, lambda: app._sandbox_settings(project.repo), env=env,
                checks=None if ticket.checks else project.checks,
                language=read_language(config_dir, env), redact=app.redact,
                valid_path=lambda path: _allowed_folder(projects, project, path),
            ),
        )
        app.preflight()
    except (InvalidPipeline, Invalid) as exc:
        claim.failed(f"the pipeline cannot run: {exc}")
        return
    except (AssignmentError, AppError, WorkspaceError) as exc:
        _needs_setup(claim, str(exc))
        return
    except Terminated as exc:
        claim.release(exc.reason)
        return
    worker = Worker(assignment.config, state_dir, app=app, queue=queue, env=env)
    worker.pipeline = assignment.pipeline
    worker.approval_required = _gate(projects, project, ticket.kind)
    if merge is not None:
        worker.plan = merge_plan(merge, project.integration_branch)
    elif branch_merge is not None:
        worker.plan = opening_plan(branch_merge)
    try:
        worker.process(claim)
    finally:
        app.close()
    ended = queue.get(ticket.id)
    if ended is None or ended.state != "done" or not (ended.result or {}).get("sha"):
        return
    if merge is not None:
        MergeDesk(queue, integration).finished(ended)
    elif branch_merge is not None:
        BranchDesk(queue, integration).finished(ended)
    else:
        integration.refresh_after(project)


def _allowed_folder(projects: ProjectStore, project: ProjectDoc, path: str) -> bool:
    wanted = project.model_copy(update={"extra_ro_paths": [*project.extra_ro_paths, path]})
    return not any(i.path.startswith("extra_ro_paths") for i in projects.validate(wanted))


def _gate(projects: ProjectStore, project: ProjectDoc, kind: str):
    """Read at the gate, not at the start: the user can switch the mode while the ticket runs."""
    def required() -> bool:
        if kind == "merge":
            return False            # nothing of the user's moves before their own click on the merge
        try:
            return projects.get(project.id).doc.mode == "manual"
        except Exception:
            return True
    return required


