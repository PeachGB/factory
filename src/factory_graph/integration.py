"""The integration branch of each project, and the worktree where the user finds the finished work.

That worktree is detached at the tip of the branch: a branch that is checked out somewhere cannot be
moved by a ticket that lands. Nothing here touches the user's own checkout.
"""
from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .api.schema import ProjectDoc
from .contracts import DiffResult, WorkspaceError, WorkspaceInfo
from .gitflow import GitWorkspace, _Ctx, _Record
from .queue import Ticket, TicketQueue


@dataclass(frozen=True)
class Tips:
    """Where both branches are now; `target` is None when the project has none or it is gone."""
    integration: str
    target: str | None


class ProjectGit(GitWorkspace):
    """The safe git of gitflow.py, on the repository of one project."""

    def __init__(self, state_dir: Path, project: ProjectDoc, until: float | None = None) -> None:
        """`until`: when every git call of this object must have ended, by time.monotonic."""
        super().__init__(state_dir, project.integration_branch)
        self._deadline = until
        self.project = project
        root, git_dir, common = self._discover(Path(project.repo))
        self.repo = _Ctx(cwd=root, git_dir=common)
        self._checkout = _Ctx(cwd=root, git_dir=git_dir, work_tree=root)
        self.integration_ref = f"refs/heads/{project.integration_branch}"
        self.target_ref = None if project.target_branch is None else f"refs/heads/{project.target_branch}"

    # --- branches ------------------------------------------------------------------

    def tips(self) -> Tips:
        """Creates the integration branch the first time, from the user's branch."""
        target = None if self.target_ref is None else self._rev(self.repo, self.target_ref)
        tip = self._rev(self.repo, self.integration_ref)
        if tip is None:
            start = target or self._start_commit(self.repo, self._checkout)
            self._update_ref(self.repo, self.integration_ref, start, "0" * len(start))
            tip = self._rev(self.repo, self.integration_ref)
            if tip is None:
                raise WorkspaceError(f"Could not create the branch {self.project.integration_branch}.")
        return Tips(tip, target)

    def follow_target(self) -> bool:
        """Bring in the user's own commits when that is a fast-forward. If both sides have commits the
        next merge joins them."""
        tips = self.tips()
        if tips.target is None or tips.target == tips.integration:
            return False
        if not self._is_ancestor(self.repo, tips.integration, tips.target):
            return False
        return self.advance(tips.target, tips.integration)

    def advance(self, sha: str, old: str) -> bool:
        if self._find_checked_out(self.repo, self.integration_ref)[0] is not None:
            return False            # moving it would leave that checkout showing changes nobody made
        return self._update_ref(self.repo, self.integration_ref, sha, old).exit_code == 0

    # --- the integration worktree -----------------------------------------------------

    def _open(self, wt: Path, tip: str) -> _Record:
        """The registered worktree at `wt`, created if it is missing."""
        entry, _ = self._find_worktree(self.repo, wt)
        if entry is not None and not wt.is_dir():
            self._run(self.repo, ["worktree", "prune", "--expire", "now"])
            entry = None
        pending = entry is None
        if entry is None:
            if wt.is_symlink() or (wt.exists() and any(wt.iterdir())):
                raise WorkspaceError(f"Refusing to touch the folder {wt}: it is not a worktree of this repository.")
            wt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._run(self.repo, ["worktree", "add", "--no-checkout", "--detach", str(wt), tip])
        content, admin = self._read_gitfile(wt / ".git")
        if admin.resolve().parent != (self.repo.git_dir / "worktrees").resolve():
            raise WorkspaceError("The integration worktree points outside this repository.")
        rec = _Record(
            path=wt, branch="", git_dir=admin.resolve(), common_dir=self.repo.git_dir, repo=self.repo.cwd,
            git_file=content, base_sha=tip, checkout_pending=pending,
        )
        self._save_record(rec)
        return rec

    def refresh(self, wt: Path) -> str | None:
        """Show the tip of the integration branch in `wt`. Local edits are saved under a ref first;
        returns that ref. Ignored files stay."""
        tip = self.tips().integration
        self._check_filter_attributes(self.repo, tip)
        rec = self._open(wt, tip)
        ctx = _Ctx(cwd=wt, git_dir=rec.git_dir, work_tree=wt)
        self._secure_record(rec)
        saved = None
        if not rec.checkout_pending and (rec.git_dir / "index").is_file():
            head = self._rev(ctx, "HEAD")
            tree = self._worktree_tree(rec, ctx, ignore_add_errors=True)
            if head is not None and tree != self._rev_tree(ctx, "HEAD"):
                info = WorkspaceInfo(path=wt, branch=f"integration/{self.project.id}", base_sha=head)
                saved = self._save_discarded(ctx, self.repo, info, tree, head)
            elif head == tip:
                return None
        self._run(ctx, ["update-ref", "--no-deref", "HEAD", tip])
        self._reset_worktree_to_head(rec, ctx, self._rev_tree(ctx, "HEAD"))
        return saved

    def remove(self, wt: Path) -> None:
        if wt.is_dir():
            self.refresh(wt)                # saves what the user edited there
            self._run(self.repo, ["worktree", "remove", "--force", str(wt)])

    # --- diffs -------------------------------------------------------------------------

    def between(self, base: str, head: str, path: str | None, max_chars: int) -> DiffResult:
        """What a finished ticket landed. Both commits are ours, from its result."""
        if self._rev(self.repo, base) is None or self._rev(self.repo, head) is None:
            raise WorkspaceError("The commits of this ticket are not in the repository any more.")
        tail = [base, head]
        if path is not None:
            tail += ["--", self._validate_relpath(path)]
        return self._diff_trees(self.repo, tail, max_chars)


class Integration:
    """Shared by the service and the workers; a file lock per project keeps them apart."""

    def __init__(self, state_dir: Path, *, queue: TicketQueue | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.queue = queue

    def path(self, project_id: str) -> Path:
        return self.state_dir / "integration" / project_id

    def git(self, project: ProjectDoc, until: float | None = None) -> ProjectGit:
        return ProjectGit(self.state_dir, project, until)

    @contextmanager
    def locked(self, project_id: str) -> Iterator[None]:
        locks = self.state_dir / "locks"
        locks.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(locks / f"integration-{project_id}.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def refresh(self, project: ProjectDoc) -> None:
        with self.locked(project.id):
            saved = self.git(project).refresh(self.path(project.id))
        if saved is not None:
            self._event(project.id, {"id": project.id, "action": "integration_edits_saved", "ref": saved})

    def refresh_after(self, project: ProjectDoc) -> None:
        """After something landed. What landed is done: a problem here is only reported."""
        try:
            self.refresh(project)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, WorkspaceError) else type(exc).__name__
            self._event(project.id, {"id": project.id, "action": "integration_error", "error": detail})

    def ensure(self, project: ProjectDoc) -> Path:
        """The worktree to read the project from. As it is: a job never moves it under the user."""
        path = self.path(project.id)
        if not (path / ".git").is_file():
            self.refresh(project)
        return path

    def follow_target(self, project: ProjectDoc) -> None:
        with self.locked(project.id):
            moved = self.git(project).follow_target()
        if moved:
            self.refresh_after(project)

    def remove(self, project: ProjectDoc) -> None:
        with self.locked(project.id):
            self.git(project).remove(self.path(project.id))

    def discard_new(self, project_id: str, repo: Path, *, had_folder: bool, had_gitfile: bool) -> None:
        """Undoes `refresh` for a project that was never added, whose repository is being deleted too.
        Its commit is empty, so the worktree is only its .git file. Never raises."""
        if had_gitfile:
            return
        path = self.path(project_id)
        try:
            with self.locked(project_id):
                gitfile = path / ".git"
                if gitfile.is_file() and not gitfile.is_symlink():
                    text = gitfile.read_bytes()[:4096].decode("utf-8", "surrogateescape").strip()
                    admin = (path / text.removeprefix("gitdir: ")).resolve()
                    if admin.parent == (repo / ".git" / "worktrees").resolve():
                        gitfile.unlink()
                if not had_folder:
                    os.rmdir(path)
        except OSError:
            pass

    def has_worktrees(self, project_id: str) -> bool:
        assert self.queue is not None
        return any(
            (self.state_dir / "worktrees" / ticket.id).exists() for ticket in self.queue.list(project_id=project_id)
        )

    def ticket_diff(
        self, ticket: Ticket, branch: str, *, path: str | None, max_chars: int,
    ) -> tuple[DiffResult, bool] | None:
        """The ticket's work against `branch`, where it lands, and whether it is still in progress.
        None when there is nothing to show."""
        if ticket.state == "running":
            return self._recorded_diff(ticket, branch, path=path, max_chars=max_chars), True
        if ticket.state != "done":
            git = GitWorkspace(self.state_dir, branch)
            info = git.prepared(ticket.id)
            return None if info is None else (git.diff(info, path=path, max_chars=max_chars), True)
        landed = (ticket.result or {}).get("diff") or {}
        if not landed.get("base") or not landed.get("head") or not ticket.repo:
            return None
        project = ProjectDoc.model_construct(
            id="diff", repo=ticket.repo, integration_branch=branch, target_branch=None,
        )
        return self.git(project).between(landed["base"], landed["head"], path, max_chars), False

    def _recorded_tree(self, ticket_id: str) -> str | None:
        if self.queue is None:
            return None
        with self.queue.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT tree FROM runs WHERE ticket_id = ? AND tree IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (ticket_id,),
            ).fetchone()
        return None if row is None else str(row["tree"])

    def _recorded_diff(
        self, ticket: Ticket, branch: str, *, path: str | None, max_chars: int,
    ) -> DiffResult:
        empty = DiffResult(files=(), text="", truncated=False)
        tree = self._recorded_tree(ticket.id)
        if not tree or not ticket.repo:
            return empty
        project = ProjectDoc.model_construct(
            id="diff", repo=ticket.repo, integration_branch=branch, target_branch=None,
        )
        git = self.git(project)
        info = GitWorkspace(self.state_dir, branch).prepared(ticket.id)
        if info is None:
            return empty
        try:
            head = git._rev(git.repo, f"refs/heads/{info.branch}")
            integration = git._rev(git.repo, f"refs/heads/{branch}")
            base_commit = info.base_sha
            if head is not None and integration is not None:
                merged = git._merge_base(git.repo, head, integration)
                if merged is not None:
                    base_commit = merged
            base_tree = git._rev_tree(git.repo, base_commit)
            tail = [base_tree, tree]
            if path is not None:
                tail += ["--", git._validate_relpath(path)]
            return git._diff_trees(git.repo, tail, max_chars)
        except WorkspaceError:
            return empty

    def _event(self, project_id: str, data: dict[str, Any]) -> None:
        if self.queue is not None:
            with self.queue.transaction() as conn:
                self.queue.append_event(conn, None, "project", data, project_id=project_id)
