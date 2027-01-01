"""Bringing the finished work to the user's branch.

A merge ticket builds and checks the merge commit in its own worktree and leaves it under
refs/factory-graph/merge/<ticket>. The user's branch moves only in MergeDesk.apply, which is the user's
click: always a fast-forward to exactly the commit they saw, never forced or pushed. What they have
uncommitted in that checkout stays there, uncommitted, on top of the result (carry.py).
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import carry
from .api.schema import ProjectDoc
from .contracts import IntegrationResult, WorkspaceError, WorkspaceInfo
from .gitflow import GitWorkspace, _Ctx, _decode, _read_regular
from .integration import Integration, ProjectGit, Tips
from .queue import Merge, Ticket, TicketQueue

ACTIVE = ("preparing", "ready", "stale")
MAX_FILES = 50
MAX_COMMITS = 20_000
_BUSY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "index.lock")
_UNMERGED = (b"DD", b"AU", b"UD", b"UA", b"DU", b"AA", b"UU")


class MergeError(Exception):
    """`reason` and the rest are the data of the MERGE error (section 6.5)."""

    def __init__(self, reason: str, message: str = "", **data: Any) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.data = data


class MergeStateError(Exception):
    def __init__(self, state: str, allowed: tuple[str, ...]) -> None:
        super().__init__(f"the merge is {state}")
        self.state = state
        self.allowed = allowed


class MergeConflict(Exception):
    """The user confirmed a commit that is not the one prepared."""


@dataclass(frozen=True)
class Checkout:
    """Where the user has the branch, and what they have there without a commit."""
    ctx: _Ctx
    changed: tuple[str, ...]            # tracked files only
    both: tuple[str, ...]               # those that the merge changes too


def proposal_ref(ticket_id: str) -> str:
    return f"refs/factory-graph/merge/{ticket_id}"


def merge_plan(merge: Merge, integration_branch: str) -> dict[str, Any]:
    """What a lead would have written. The parts were planned and reviewed one by one."""
    into, work = merge.target_branch, integration_branch
    return {
        "summary": f"Bring the new commits of {into} into the finished work of {work}, so that {into} can "
                   "advance to the result.",
        "acceptance_criteria": [
            f"Everything {into} and {work} do on their own still works together.",
            "Nothing changes beyond what joining both sides needs.",
        ],
        "roles": [],
        "build_task": f"Resolve the conflicts between {into} and {work} and keep the intent of both sides.",
        "commit_message": f"Merge {into} into {work}",
        "question": None,
        "follow_ups": [],
    }


class MergeWorkspace(GitWorkspace):
    """The Workspace of a merge ticket: it starts at the finished work and "integrates" the user's branch
    into itself. The engine needs no special case, and the user's branch is only read."""

    def __init__(self, state_dir: Path, merge: Merge) -> None:
        super().__init__(state_dir, merge.target_branch)
        self.merge = merge

    def _start_commit(self, common_ctx: _Ctx, repo_ctx: _Ctx) -> str:
        return self.merge.integration_sha

    def commit(self, ws: WorkspaceInfo, message: str, expected_tree: str) -> str:
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        before = self._rev(ctx, "HEAD")
        sha = super().commit(ws, message, expected_tree)
        # A clean merge_integration already committed with git's default message; when the
        # commit node concludes that same tree, put the plan's message on that merge commit.
        if before is None or sha != before or sha == rec.base_sha:
            return sha
        parents = self._run(ctx, ["show", "-s", "--format=%P", sha]).stdout.split()
        if len(parents) != 2:
            return sha
        current = self._run(ctx, ["log", "-1", "--format=%B", sha]).stdout.decode("utf-8", "replace")
        if current.rstrip("\n") == message.rstrip("\n"):
            return sha
        self._run(
            ctx, ["commit", "--amend", "--file=-", "--cleanup=whitespace"],
            conf=self._identity_conf(ctx), input=message.encode("utf-8", "replace"),
        )
        return self._rev(ctx, "HEAD") or sha

    def integrate(self, ws: WorkspaceInfo) -> IntegrationResult:
        rec, common, head = self._landing(ws)
        target = self._rev(common, f"refs/heads/{self.merge.target_branch}")
        if target is None:
            raise WorkspaceError(f"The branch {self.merge.target_branch} does not exist any more.")
        if not self._is_ancestor(common, target, head):
            return IntegrationResult(
                status="moved", sha=None, detail=f"{self.merge.target_branch} advanced to {target}.",
            )
        if not self._is_ancestor(common, self.merge.integration_sha, head):
            raise WorkspaceError("The merge lost the finished work it started from.")
        ref = proposal_ref(self.merge.ticket_id)
        old = self._rev(common, ref) or "0" * len(head)
        if old != head and self._update_ref(common, ref, head, old).exit_code != 0:
            raise WorkspaceError("Could not store the merge commit.")
        return IntegrationResult(status="integrated", sha=head, detail="", base=target)

    def is_integrated(self, ws: WorkspaceInfo, sha: str) -> bool:
        rec = self._record(ws)
        common = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        return (
            self._rev(common, proposal_ref(self.merge.ticket_id)) == sha
            and self._is_ancestor(common, self.merge.integration_sha, sha)
        )


class MergeDesk:
    def __init__(
        self, queue: TicketQueue, integration: Integration,
    ) -> None:
        self.queue = queue
        self.integration = integration

    # --- reading -------------------------------------------------------------------

    def status(self, project: ProjectDoc) -> dict[str, Any]:
        """Recomputed from git each time: the user may have merged or committed by hand."""
        empty = {"ahead": 0, "behind": 0, "tickets": [], "current": None}
        try:
            git = self.integration.git(project)
            tips = git.tips()
        except WorkspaceError:
            return empty            # the repo is gone or unusable; the project's own issues say so
        if tips.target is None:
            return empty
        ahead = _commits(git, tips.target, tips.integration)
        landed = [
            {"id": t.id, "title": t.title} for t in self.queue.list(project_id=project.id, states=("done",))
            if t.kind == "work" and (t.result or {}).get("sha") in ahead
        ]
        current = self._current(project.id)
        if current is not None:
            current = self._look_again(git, tips, current)
        return {
            "ahead": len(ahead), "behind": len(_commits(git, tips.integration, tips.target)), "tickets": landed,
            "current": None if current is None or current.state == "merged" else self._view(git, tips, current),
        }

    def _current(self, project_id: str) -> Merge | None:
        return next((m for m in self.queue.merges(project_id) if m.state in ACTIVE), None)

    def _look_again(self, git: ProjectGit, tips: Tips, merge: Merge) -> Merge:
        if merge.state == "preparing":
            ticket = self.queue.get(merge.ticket_id)
            if ticket is not None and ticket.state == "cancelled":
                return self._set(merge, state="discarded")
            if ticket is None or ticket.state != "done":
                return merge
            self.finished(ticket)           # its worker died before it could say so
            merge = self.queue.get_merge(ticket.id) or merge
        assert merge.merge_sha is not None and tips.target is not None
        if git._is_ancestor(git.repo, merge.merge_sha, tips.target):
            return self._set(merge, state="merged")
        fits = git._is_ancestor(git.repo, tips.target, merge.merge_sha)
        return self._set(merge, state="ready" if fits else "stale")

    def _view(self, git: ProjectGit, tips: Tips, merge: Merge) -> dict[str, Any]:
        blocked, kept = None, 0
        if merge.state == "stale":
            blocked = {"reason": "target_moved"}
        elif merge.state == "ready":
            try:
                kept = self.kept(git, merge, tips)
            except MergeError as exc:
                blocked = {"reason": exc.reason, **exc.data}
        return {
            "ticket_id": merge.ticket_id, "state": merge.state, "target_branch": merge.target_branch,
            "target_sha": merge.target_sha, "integration_sha": merge.integration_sha, "merge_sha": merge.merge_sha,
            "blocked": blocked, "kept": kept,
        }

    def kept(self, git: ProjectGit, merge: Merge, tips: Tips, resolved: carry.Resolved | None = None) -> int:
        """How many files with uncommitted changes the merge would leave as they are. Raises what stops it."""
        place = self._check_checkout(git, merge, tips, resolved)
        return 0 if place is None else len(place.changed)

    def _set(self, merge: Merge, **fields: Any) -> Merge:
        if all(getattr(merge, key) == value for key, value in fields.items()):
            return merge
        updated = self.queue.update_merge(merge.ticket_id, **fields)
        if updated.state != merge.state:
            with self.queue.transaction() as conn:
                self.queue.append_event(
                    conn, None, "merge", {"ticket_id": merge.ticket_id, "state": updated.state},
                    project_id=merge.project_id,
                )
        return updated

    # --- preparing --------------------------------------------------------------------

    def prepare(self, project: ProjectDoc) -> dict[str, Any]:
        with self.integration.locked(project.id):
            git = self.integration.git(project)
            tips = git.tips()
            if tips.target is None:
                raise MergeError("no_target", "the project has no branch to merge into")
            current = self._current(project.id)
            if current is not None:
                current = self._look_again(git, tips, current)
            if git._is_ancestor(git.repo, tips.integration, tips.target):
                raise MergeError("nothing", "everything is already in the user's branch")
            if current is not None and current.state in ACTIVE:
                if current.state == "preparing":
                    raise MergeStateError("preparing", ("ready", "stale", "discarded"))
                if current.state == "ready" and current.integration_sha == tips.integration:
                    return self._view(git, tips, current)
                self._discard(git, current)
            branch = str(project.target_branch)
            if git._is_ancestor(git.repo, tips.target, tips.integration):
                # Nothing new on the user's side: what was checked ticket by ticket is the result.
                merge_id = f"m-{secrets.token_hex(4)}"
                git._run(git.repo, ["update-ref", proposal_ref(merge_id), tips.integration])
                merge = self.queue.add_merge(
                    merge_id, project.id, branch, tips.target, tips.integration, merge_sha=tips.integration,
                    state="ready",
                )
            else:
                ticket = self.queue.add(
                    f"Merge de {project.integration_branch} con {branch}", repo=project.repo, priority="high",
                    project_id=project.id, kind="merge", start="now",
                )
                merge = self.queue.add_merge(ticket.id, project.id, branch, tips.target, tips.integration)
            return self._view(git, tips, merge)

    def finished(self, ticket: Ticket) -> None:
        """The merge ticket is done: its commit waits for the user."""
        merge = self.queue.get_merge(ticket.id)
        if merge is not None and merge.state == "preparing":
            self._set(merge, state="ready", merge_sha=(ticket.result or {})["sha"])

    def discard(self, project: ProjectDoc, ticket_id: str) -> None:
        merge = self._need(project, ticket_id)
        if merge.state not in ACTIVE:
            raise MergeStateError(merge.state, ACTIVE)
        with self.integration.locked(project.id):
            merge = self._need(project, ticket_id)
            if merge.state not in ACTIVE:
                raise MergeStateError(merge.state, ACTIVE)
            self._discard(self.integration.git(project), merge)

    def _discard(self, git: ProjectGit, merge: Merge) -> None:
        git._run(git.repo, ["update-ref", "-d", proposal_ref(merge.ticket_id)], check=False)
        self._set(merge, state="discarded")

    def _need(self, project: ProjectDoc, ticket_id: str) -> Merge:
        merge = self.queue.get_merge(ticket_id)
        if merge is None or merge.project_id != project.id:
            raise LookupError(ticket_id)
        return merge

    # --- the user's click ----------------------------------------------------------------

    def apply(self, project: ProjectDoc, ticket_id: str, merge_sha: str) -> dict[str, Any]:
        with self.integration.locked(project.id):
            merge = self._need(project, ticket_id)
            if merge.merge_sha is not None and merge.merge_sha != merge_sha:
                raise MergeConflict(merge.merge_sha)
            if merge.state not in ("ready", "stale", "merged"):
                raise MergeStateError(merge.state, ("ready",))
            git = self.integration.git(project)
            for _attempt in range(3):
                tips = git.tips()
                if merge.target_branch != project.target_branch or tips.target is None:
                    raise MergeError("no_target", "the project merges into another branch now")
                if git._is_ancestor(git.repo, merge_sha, tips.target):
                    break
                if not git._is_ancestor(git.repo, tips.target, merge_sha):
                    self._set(merge, state="stale")
                    raise MergeError("target_moved", "the user's branch has new commits")
                self._advance(git, merge, tips)
            else:
                raise MergeError("failed", "the user's branch keeps moving")
            tips = git.tips()
            merge = self._set(merge, state="merged")
            if git._is_ancestor(git.repo, tips.integration, merge_sha):
                git.advance(merge_sha, tips.integration)
            view = self._view(git, tips, merge)
        self.integration.refresh_after(project)
        return view

    def _advance(
        self, git: ProjectGit, merge: Merge, tips: Tips, *, deref: bool = True, resolved: carry.Resolved | None = None,
    ) -> None:
        assert tips.target is not None and merge.merge_sha is not None
        target_ref = str(git.target_ref)
        place = self._check_checkout(git, merge, tips, resolved)
        if place is None:
            git._update_ref(git.repo, target_ref, merge.merge_sha, tips.target, deref=deref)   # lost race: look again
            return
        checkout = place.ctx
        where = {"path": str(checkout.cwd), "command": _command(checkout.cwd, merge.merge_sha)}
        # git merge moves whatever is checked out, and the user can switch branch while the checks above run.
        if _checked_out(git, checkout) != target_ref:
            raise MergeError("in_progress", "that checkout is on another branch now", **where)
        if place.both:
            try:
                carry.land(
                    git, checkout, tips.target, merge.merge_sha, place.both, merge.ticket_id,
                    lambda: _checked_out(git, checkout) == target_ref, resolved,
                )
            except carry.Clash as exc:
                raise MergeError("dirty", "the same lines changed", files=list(exc.files[:MAX_FILES]), **where) from exc
            except FileExistsError as exc:
                raise MergeError("in_progress", "another git operation is in progress there", **where) from exc
            except carry.InTheWay as exc:
                raise MergeError("untracked", str(exc), files=list(exc.files[:MAX_FILES]), path=where["path"]) from exc
            except carry.Half as exc:
                raise MergeError("failed", str(exc), saved=exc.saved, path=where["path"]) from exc
            except (WorkspaceError, OSError) as exc:
                raise MergeError("failed", str(exc), path=where["path"]) from exc
            return
        result = git._run(
            checkout, ["merge", "--ff-only", "--no-autostash", "--no-stat", merge.merge_sha],
            conf=("merge.autoStash=false", "submodule.recurse=false"), check=False,
        )
        tip = git._rev(git.repo, target_ref)
        if result.exit_code != 0 and tip == tips.target:
            message = _decode(result.stderr).strip()[:2000]
            raise MergeError("failed", message or "git could not advance the branch", **where)
        now = _checked_out(git, checkout)
        if result.exit_code == 0 and now != target_ref and tip != merge.merge_sha:
            raise MergeError(
                "failed",
                f"that checkout changed to {json.dumps(now or 'a commit without a branch')} while {target_ref} was "
                f"advancing. Look at it: it may have moved to {merge.merge_sha}", **where,
            )

    def _check_checkout(
        self, git: ProjectGit, merge: Merge, tips: Tips, resolved: carry.Resolved | None = None,
    ) -> Checkout | None:
        """Where the user has the branch checked out, or None. Raises when it cannot advance there now."""
        assert merge.merge_sha is not None and tips.target is not None
        target_ref = str(git.target_ref)
        # A detached worktree mid-rebase does not show the branch; check HEAD's saved ref name.
        for entry in git._parse_worktrees(git.repo):
            raw_path = entry.get("worktree")
            if not raw_path:
                continue
            path = Path(raw_path)
            if not path.is_dir():
                continue
            try:
                git_dir = Path(git._one(
                    _Ctx(cwd=path, git_dir=None),  # type: ignore[arg-type]
                    ["rev-parse", "--path-format=absolute", "--absolute-git-dir"],
                ))
            except Exception:
                continue
            for state_name in ("rebase-merge", "rebase-apply"):
                try:
                    head_name = _read_regular(git_dir / state_name / "head-name").decode("utf-8", "replace").strip()
                except OSError:
                    continue
                if head_name == target_ref:
                    raise MergeError(
                        "in_progress", "another git operation is in progress there",
                        path=str(path), command=_command(path, merge.merge_sha),
                    )
        entry, _ = git._find_checked_out(git.repo, target_ref)
        if entry is None or not Path(entry["worktree"]).is_dir():
            if resolved is not None:
                raise MergeError("changes_gone", "the uncommitted changes are not there any more")
            return None
        path = Path(entry["worktree"])
        git_dir = Path(git._one(
            _Ctx(cwd=path, git_dir=None), ["rev-parse", "--path-format=absolute", "--absolute-git-dir"],  # type: ignore[arg-type]
        ))
        checkout = _Ctx(cwd=path, git_dir=git_dir, work_tree=path)
        where = {"path": str(path), "command": _command(path, merge.merge_sha)}
        if any((git_dir / name).exists() for name in _BUSY):
            raise MergeError("in_progress", "another git operation is in progress there", **where)
        status = git._run(
            checkout,
            [
                "status", "--porcelain=v1", "-z", "--untracked-files=no", "--no-renames",
                "--ignore-submodules=dirty",
            ],
            env_extra={"GIT_OPTIONAL_LOCKS": "0"}, allow_truncated=True,
        )
        entries = [item for item in status.stdout.split(b"\0") if item]
        unfinished = [_decode(item[3:]) for item in entries if item[:2] in _UNMERGED]
        if unfinished:                  # after `git stash apply`, for one: git keeps no other trace of it
            raise MergeError("in_progress", "there are conflicts to resolve there", files=unfinished[:MAX_FILES], **where)
        changed = tuple(_decode(item[3:]) for item in entries)
        both: tuple[str, ...] = ()
        if changed:
            landing = git._run(
                git.repo, ["diff", "--no-renames", "--name-only", "-z", tips.target, merge.merge_sha],
                max_output=20_000_000,
            )
            touched = {_decode(item) for item in landing.stdout.split(b"\0") if item}
            both = tuple(name for name in changed if name in touched)
        if resolved is not None and not both:       # landing now would throw away what DevOps joined
            raise MergeError("changes_gone", "the uncommitted changes are not there any more", path=str(path))
        if both:
            try:
                carry.check(git, checkout, tips.target, merge.merge_sha, both, resolved)
            except carry.Clash as exc:
                raise MergeError("dirty", "the same lines changed", files=list(exc.files[:MAX_FILES]), **where) from exc
            except carry.InTheWay as exc:
                raise MergeError("untracked", str(exc), files=list(exc.files[:MAX_FILES]), path=str(path)) from exc
            except (WorkspaceError, OSError) as exc:
                if git._expired():
                    raise
                raise MergeError("failed", str(exc), files=list(both[:MAX_FILES]), path=str(path)) from exc
        added = git._run(
            git.repo, ["diff", "--no-renames", "--name-only", "--diff-filter=A", "-z", tips.target, merge.merge_sha],
            max_output=20_000_000,
        )
        in_the_way: list[str] = []
        if added.stdout:
            tracked_res = git._run(
                git.repo, ["ls-tree", "-r", "-z", "--name-only", tips.target],
                max_output=20_000_000,
            )
            tracked = {
                _decode(item) for item in tracked_res.stdout.split(b"\0") if item
            } | set(both)               # new files of the user that git already knows were joined above
            in_the_way = [
                name for item in added.stdout.split(b"\0")
                if item and carry.in_the_way(path, name := _decode(item), tracked)
            ]
        if in_the_way:
            raise MergeError("untracked", "new files are already there", files=in_the_way[:MAX_FILES], **({"path": str(path)} if both else where))
        return Checkout(checkout, changed, both)


def _checked_out(git: ProjectGit, checkout: _Ctx) -> str | None:
    """The branch that HEAD of this worktree ends in, or None when it is detached."""
    head = git._run(checkout, ["symbolic-ref", "--quiet", "HEAD"], check=False)
    return _decode(head.stdout).rstrip("\n") if head.exit_code == 0 else None


def _command(path: Path, sha: str) -> str:
    return f"git -C {shlex.quote(str(path))} merge --ff-only {sha}"


def _commits(git: ProjectGit, old: str, new: str) -> set[str]:
    """The commits of `new` that `old` does not have."""
    result = git._run(
        git.repo, ["rev-list", f"--max-count={MAX_COMMITS}", new, f"^{old}", "--"], max_output=2_000_000,
    )
    return set(_decode(result.stdout).split())
