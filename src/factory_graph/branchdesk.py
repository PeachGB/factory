"""The user's side of merging their own branches: which ones can go, the ticket, and the final click.

The ticket does the work in its own worktree and leaves the result under refs/factory-graph/merge/<ticket>. The
source branches are only read. The destination moves only in BranchDesk.apply, with the rules of MergeDesk.apply.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from . import carry
from .api.schema import ProjectDoc
from .branchmerge import UNCOMMITTED, plain
from .contracts import WorkspaceError, shown
from .gitflow import _LIST_CAP, _Ctx, _decode
from .integration import Integration, ProjectGit, Tips
from .mergeflow import ACTIVE, MergeConflict, MergeDesk, MergeError, MergeStateError, proposal_ref
from .queue import BranchMerge, ConflictError, Merge, Source, Ticket, TicketQueue

MAX_SOURCES = 10
MAX_OPEN = 5
MAX_LISTED = 500
MAX_DIRTY_CHECKS = 20
MAX_NAME = 255
MAX_SUBJECT = 200
MAX_MESSAGE = 64 * 1024     # a commit message longer than this is not read for its subject
READ_S = 30.0               # for all the git calls of the list
VIEW_S = 10.0               # and of the other reads
CREATE_S = 20.0             # for all the git calls of a create, with the filters
READS = 3                   # reads that may run git at once: the service has few threads, for every project
PROJECT_READS = 2           # and of one project, so that a slow repository leaves a place for the others
VIEW_WAIT_S = 0.5           # for one of them, before answering with what is stored
LIST_WAIT_S = 2.0
RETRY_S = 10.0              # to tell the branches git cannot read from the others
DIRTY_S = 10.0
FILTERS_S = 10.0
LAST_LOOK_S = 5.0           # of a create, kept for what it does with the project locked
_HEADS = "refs/heads/"
_PINS = "refs/factory-graph/pins/"         # <ticket>/<sha>
_RESULTS = proposal_ref("")


class ReadsBusy(Exception):
    """There is no free place to read the branches, and nothing stored to answer with."""


class Tip(Protocol):
    """A branch as the user saw it."""

    @property
    def name(self) -> str: ...
    @property
    def sha(self) -> str: ...


@dataclass(frozen=True)
class _Head:
    sha: str
    alias: bool             # a symbolic ref: moving it moves another branch
    usable: bool = True     # it points to a commit that is there
    size: int = 0           # of that commit, with its message


class BranchDesk:
    def __init__(self, queue: TicketQueue, integration: Integration) -> None:
        self.queue = queue
        self.integration = integration
        self._desk = MergeDesk(queue, integration)      # for its checkout rules, which only read merge_sha and the tip
        self._ancestry: dict[tuple[str, str], bool] = {}
        self._reads = threading.BoundedSemaphore(READS)
        self._project_reads: dict[str, threading.BoundedSemaphore] = {}

    # --- the branches ------------------------------------------------------------------

    def branches(self, project: ProjectDoc, target: str | None = None) -> dict[str, Any]:
        """The local branches, newest first, each with the reason it cannot be a source or the destination."""
        with self._reading(project, LIST_WAIT_S) as free:
            if not free:
                raise ReadsBusy("too many reads of branches at once; try again")
            return self._branches(project, target)

    @contextmanager
    def _reading(self, project: ProjectDoc, wait_s: float) -> Iterator[bool]:
        until = time.monotonic() + wait_s
        mine = self._project_reads.setdefault(project.id, threading.BoundedSemaphore(PROJECT_READS))
        if not mine.acquire(timeout=wait_s):
            yield False
            return
        try:
            free = self._reads.acquire(timeout=max(0.0, until - time.monotonic()))
            try:
                yield free
            finally:
                if free:
                    self._reads.release()
        finally:
            mine.release()

    def _branches(self, project: ProjectDoc, target: str | None) -> dict[str, Any]:
        git = self.integration.git(project, time.monotonic() + READ_S)
        heads = self._checked(git, self._heads(git))
        name = target if target is not None else project.target_branch
        into = heads.get(name) if name is not None else None
        if name is None or into is None or self._refused(project, name, into) is not None:
            name = into = None
        rows = self._described(git, {n: head for n, head in heads.items() if head.usable}, into)
        rows += [{"name": n} for n, head in heads.items() if not head.usable]
        looked, until = 0, time.monotonic() + DIRTY_S
        branches = []
        for row in rows[:MAX_LISTED]:
            head = heads[row["name"]]
            reason = self._refused(project, row["name"], head)
            contained = "contained" if row.get("ahead") == 0 else None
            path = row.get("checked_out")
            dirty = False
            if path and reason is None and looked < MAX_DIRTY_CHECKS and time.monotonic() < until:
                looked += 1
                with git._within(until - time.monotonic()):
                    dirty = _dirty(git, Path(path))
            branches.append({
                "name": shown(row["name"]), "sha": head.sha if head.usable else None, "date": row.get("date"),
                "subject": shown(row.get("subject", ""))[:MAX_SUBJECT],
                "ahead": row.get("ahead"), "behind": row.get("behind"),
                "checked_out": shown(path) if path else None, "dirty": dirty,
                "source_reason": reason or ("destination" if row["name"] == name else contained),
                "target_reason": reason,
            })
        return {
            "target": None if into is None else {"name": name, "sha": into.sha},
            "branches": branches, "truncated": len(rows) > MAX_LISTED,
        }

    def _heads(self, git: ProjectGit) -> dict[str, _Head]:
        """Every branch by its exact name, without opening its commit: one broken ref ends the richer formats."""
        listed = git._run(
            git.repo, ["for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)%00", _HEADS],
            max_output=_LIST_CAP,
        )
        return {
            _decode(ref)[len(_HEADS):]: _Head(_decode(sha), bool(symref))
            for ref, sha, symref in _records(listed.stdout, 3)
        }

    def _checked(self, git: ProjectGit, heads: dict[str, _Head]) -> dict[str, _Head]:
        if not heads:
            return heads
        found = git._run(
            git.repo, ["cat-file", "--batch-check=%(objecttype) %(objectsize)"],
            input="".join(f"{head.sha}\n" for head in heads.values()).encode("ascii"), max_output=_LIST_CAP,
        )
        checked = {}
        for (name, head), line in zip(heads.items(), _decode(found.stdout).splitlines(), strict=True):
            kind, _, size = line.partition(" ")         # `<sha> missing` when it is not there
            checked[name] = replace(head, usable=kind == "commit", size=int(size) if kind == "commit" else 0)
        return checked

    def _described(self, git: ProjectGit, heads: Mapping[str, _Head], into: _Head | None) -> list[dict[str, Any]]:
        """The newest branches with what the list shows. One that git cannot describe comes last, by its name."""
        # The dates by commit and the rest only for what is shown: git compares every ref with every name it is
        # given, and thousands of branches with the destination in much more time than anybody waits.
        with git._within(READ_S):
            stamps = self._by_halves(git, list({head.sha for head in heads.values()}), self._timestamps)
            dates = {name: _date(stamps[head.sha]) for name, head in heads.items() if head.sha in stamps}
            newest = sorted(dates, key=lambda name: (dates[name] or "", name), reverse=True)[:MAX_LISTED + 1]
            counts = [] if into is None else [f"ahead-behind:{into.sha}"]
            found = self._fields(git, newest, ["worktreepath", *counts])
            subjects = self._fields(
                git, [name for name in newest if heads[name].size <= MAX_MESSAGE], ["contents:subject"],
            )
        rows = []
        for name in newest:
            path, *compared = found.get(name, [""])
            ahead, behind = map(int, compared[0].split()) if compared else (None, None)
            rows.append({
                "name": name, "date": dates[name], "checked_out": path, "subject": subjects.get(name, [""])[0],
                "ahead": ahead, "behind": behind,
            })
        if len(newest) <= MAX_LISTED:
            rows += [{"name": name} for name in heads if name not in dates]
        return rows

    def _by_halves(
        self, git: ProjectGit, items: Sequence[str], ask: Callable[[ProjectGit, Sequence[str]], dict[str, Any]],
    ) -> dict[str, Any]:
        """One commit that git cannot read ends the whole call: then it asks for each half, and leaves out what it
        cannot answer for, or not in time."""
        if not items:
            return {}
        try:
            return ask(git, items)
        except WorkspaceError:
            if len(items) == 1:
                return {}
            half = len(items) // 2
            with git._within(RETRY_S):
                return self._by_halves(git, items[:half], ask) | self._by_halves(git, items[half:], ask)

    def _timestamps(self, git: ProjectGit, shas: Sequence[str]) -> dict[str, str]:
        listed = git._run(
            git.repo, ["rev-list", "--no-walk=unsorted", "--timestamp", "--stdin"],
            input="".join(f"{sha}\n" for sha in shas).encode("ascii"), max_output=_LIST_CAP,
        )
        lines = (line.split() for line in _decode(listed.stdout).splitlines())
        return {sha: stamp for stamp, sha in lines}

    def _fields(self, git: ProjectGit, names: Sequence[str], fields: Sequence[str]) -> dict[str, list[str]]:
        """Those fields of each branch, as for-each-ref names them."""
        def ask(git: ProjectGit, names: Sequence[str]) -> dict[str, list[str]]:
            listed = git._run(
                git.repo, [
                    "for-each-ref", "--stdin",
                    "--format=" + "".join(f"%({field})%00" for field in ("refname", *fields)),
                ],
                input=b"".join(os.fsencode(f"{_HEADS}{name}\n") for name in names), max_output=_LIST_CAP,
            )
            rows = (list(map(_decode, record)) for record in _records(listed.stdout, len(fields) + 1))
            return {ref[len(_HEADS):]: values for ref, *values in rows}
        return self._by_halves(git, names, ask)

    def _refused(self, project: ProjectDoc, name: str, head: _Head) -> str | None:
        """Why a branch is neither a source nor a destination, whatever the other side is."""
        if shown(name) != name:
            return "encoding"
        if len(name) > MAX_NAME or name.startswith("-") or name == "HEAD":
            return "name"
        if head.alias:
            return "symbolic"
        if not head.usable:
            return "not_commit"
        if name == project.integration_branch:
            return "integration"
        prefix, _, ticket_id = name.partition("/")
        if prefix == "factory" and ticket_id and self.queue.get(ticket_id) is not None:
            return "ticket"
        return None

    # --- the ticket --------------------------------------------------------------------

    def create(
        self, project: ProjectDoc, target: Tip, sources: Sequence[Tip], client_key: str,
        again: Callable[[], ProjectDoc] | None = None,
    ) -> dict[str, Any]:
        """`again` reads the project once more when its lock is held."""
        if not 1 <= len(sources) <= MAX_SOURCES:
            raise ValueError(f"a merge takes 1 to {MAX_SOURCES} branches")
        # Before looking at the branches: a repeated call is the same ticket even if they moved meanwhile.
        known = self._by_key(project, client_key)
        if known is None:
            until = time.monotonic() + CREATE_S
            try:
                git = self._git(project, target.name, until)
                project, known = self._create(project, git, target, sources, client_key, again)
            except WorkspaceError as exc:
                if time.monotonic() < until:
                    raise
                raise MergeError(
                    "failed", "it takes too long to compare the history of these branches; "
                    "`git commit-graph write --reachable` in the repository makes it faster",
                ) from exc
        return self._shown(project, known)

    def _create(
        self, project: ProjectDoc, git: ProjectGit, target: Tip, sources: Sequence[Tip], client_key: str,
        again: Callable[[], ProjectDoc] | None,
    ) -> tuple[ProjectDoc, BranchMerge]:
        # A stranger's branch can make these slow, and they depend only on the commits: not with the project locked.
        unfit, inside = self._unfit(project, git, target, sources)
        asked = time.monotonic()
        with self.integration.locked(project.id):
            waited = time.monotonic() - asked
            project = self._same(project, again)
            known = self._by_key(project, client_key)
            if known is not None:
                return project, known
            try:
                if len([row for row in self._settled(project, git) if row.state in ACTIVE]) >= MAX_OPEN:
                    raise MergeError("too_many", f"the project has {MAX_OPEN} open branch merges")
                refused = self._refusals(project, git, target, sources, unfit)
                if refused:
                    raise MergeError("branches", "some branches cannot be merged", branches=refused)
                return project, self._add(
                    project, git, target.name, target.sha, target.sha,
                    [Source(source.name, source.sha, inside.get(source.name)) for source in sources], client_key,
                )
            except WorkspaceError as exc:
                if git._expired() and git._deadline is not None and time.monotonic() - waited < git._deadline:
                    raise MergeError("failed", "the project was busy with something else; try again") from exc
                raise

    @staticmethod
    def _same(project: ProjectDoc, again: Callable[[], ProjectDoc] | None) -> ProjectDoc:
        """The project as it is now. Fails when it is gone, or in another repository."""
        if again is None:
            return project
        now = again()
        if now.repo != project.repo:
            raise MergeError("failed", "the project changed meanwhile; try again")
        return now

    def _by_key(self, project: ProjectDoc, client_key: str) -> BranchMerge | None:
        ticket = self.queue.ticket_by_client_key(client_key)
        if ticket is None:
            return None
        row = self.queue.get_branch_merge(ticket.id)
        if row is None or row.project_id != project.id:
            raise ConflictError(f"client key already used: {client_key}")
        return row

    def _refusals(
        self, project: ProjectDoc, git: ProjectGit, target: Tip, sources: Sequence[Tip],
        unfit: Mapping[str, str | None] | None = None,
    ) -> list[dict[str, str]]:
        """Everything wrong with the choice at once. The names must be branches exactly as listed, so nothing
        like `main~1` gets resolved, and the tips the ones the user saw. `unfit` is what _unfit found out."""
        listed = self._heads(git)
        wanted = {tip.name for tip in (target, *sources)}
        heads = self._checked(git, {name: head for name, head in listed.items() if name in wanted})

        def about(tip: Tip) -> str | None:
            head = heads.get(tip.name)
            if head is None:
                return "missing"
            return self._refused(project, tip.name, head) or ("moved" if head.sha != tip.sha else None)

        refused = []
        target_reason = about(target)
        if target_reason is not None:
            refused.append({"name": target.name, "reason": target_reason})
        seen: set[str] = set()
        for source in sources:
            reason = "duplicate" if source.name in seen else about(source)
            seen.add(source.name)
            if reason is None and source.name == target.name:
                reason = "destination"
            if reason is None and target_reason is None and unfit is not None:
                reason = unfit.get(source.sha, "moved")     # not looked at: it was not like this a moment ago
            if reason is not None:
                refused.append({"name": source.name, "reason": reason})
        return refused

    def _unfit(
        self, project: ProjectDoc, git: ProjectGit, target: Tip, sources: Sequence[Tip],
    ) -> tuple[dict[str, str | None], dict[str, str]]:
        """By commit, why its content cannot be merged, or None. By name, the first earlier branch it came inside."""
        others = [source for source in sources if source.name != target.name]
        refused = {item["name"] for item in self._refusals(project, git, target, others)}
        if target.name in refused:
            return {}, {}
        found: dict[str, str | None] = {}
        for source in others:
            sha = source.sha
            if source.name in refused or sha in found:
                continue
            if git._is_ancestor(git.repo, sha, target.sha):
                found[sha] = "contained"
            else:
                found[sha] = "unrelated" if git._merge_base(git.repo, sha, target.sha) is None else None
        inside: dict[str, str] = {}
        if not refused and not any(found.values()):         # it will be refused otherwise
            for index, source in enumerate(others):
                holder = next((o for o in others[:index] if git._is_ancestor(git.repo, source.sha, o.sha)), None)
                if holder is not None:
                    inside[source.name] = holder.name
        until = time.monotonic() + FILTERS_S
        if git._deadline is not None:
            until = min(until, git._deadline - LAST_LOOK_S)
        for sha, reason in found.items():
            if reason is None and self._has_filters(git, sha, until):
                found[sha] = "filters"
        return found, inside

    def _has_filters(self, git: ProjectGit, sha: str, until: float) -> bool:
        """False too when there is no time left: the ticket looks again before it merges the branch."""
        try:
            with git._within(until - time.monotonic()):
                return git._find_filter_attribute(git.repo, sha) is not None
        except WorkspaceError:
            if time.monotonic() < until:
                raise
            return False

    def _add(
        self, project: ProjectDoc, git: ProjectGit, target: str, target_sha: str, start_sha: str,
        sources: Sequence[Source], client_key: str, *, replaces: str | None = None, title: str | None = None,
        checks: Sequence[str] | None = None,
    ) -> BranchMerge:
        # Before the row, which gives the id: a ticket never waits on commits that git may drop.
        shas = {target_sha, start_sha, *(source.sha for source in sources)}
        self._sweep(git, project.id)        # also a ref of a received repository that is in the way of these
        self._move_refs(git, [f"update {_PINS}{_unborn(project.id)}/{sha} {sha}" for sha in shas])
        count = "1 rama" if len(sources) == 1 else f"{len(sources)} ramas"
        row = self.queue.add_branch_merge(
            title=title or f"Merge de {count} en {plain(target)}", details=_details(target, target_sha, sources),
            repo=project.repo, project_id=project.id, target_branch=target, target_sha=target_sha,
            start_sha=start_sha, sources=sources, client_key=client_key, replaces=replaces, checks=checks,
        )
        try:
            self._sweep(git, project.id)
        except WorkspaceError:
            pass                    # the ticket exists, and the pins above keep its commits until the next sweep
        return row

    def renew(
        self, project: ProjectDoc, ticket_id: str, again: Callable[[], ProjectDoc] | None = None,
    ) -> dict[str, Any]:
        """A new ticket for a result the destination left behind. What was accepted is not merged again, unless
        the destination was rewritten."""
        with self.integration.locked(project.id):
            project = self._same(project, again)
            known = self._by_key(project, f"renew:{ticket_id}") or self._renew(project, ticket_id)
        return self._shown(project, known)

    def _renew(self, project: ProjectDoc, ticket_id: str) -> BranchMerge:
        row = self._need(project, ticket_id)
        git = self._git(project, row.target_branch)
        row = self._settle(git, row)
        if row.state != "stale" or row.merge_sha is None:
            raise MergeStateError(row.state, ("stale",))
        tip = self._destination(project, git, row)
        kept = git._is_ancestor(git.repo, row.target_sha, tip)
        if not kept and all(git._is_ancestor(git.repo, source.sha, tip) for source in row.sources):
            raise MergeError("nothing", "the destination already has these branches")
        new = self._add(
            project, git, row.target_branch, tip, row.merge_sha if kept else tip, row.sources, f"renew:{ticket_id}",
            replaces=ticket_id,
        )
        self._event(replace(row, state="discarded"))
        return new

    def join(
        self, project: ProjectDoc, ticket_id: str, merge_sha: str, again: Callable[[], ProjectDoc] | None = None,
    ) -> dict[str, Any]:
        """A ticket where DevOps joins the user's uncommitted changes with a merge that changes the same lines.
        Nothing of the user's moves: they accept the result like any other, and it stays uncommitted."""
        with self.integration.locked(project.id):
            project = self._same(project, again)
            row = self._join(project, ticket_id, merge_sha)
        return self._shown(project, row)

    def _join(self, project: ProjectDoc, ticket_id: str, merge_sha: str) -> BranchMerge:
        ready: Merge | BranchMerge | None = (
            self.queue.get_branch_merge(ticket_id) or self.queue.get_merge(ticket_id)
        )
        if ready is None or ready.project_id != project.id:
            raise LookupError(ticket_id)
        if ready.merge_sha != merge_sha:
            raise MergeConflict(str(ready.merge_sha))
        if ready.state != "ready":
            raise MergeStateError(ready.state, ("ready",))
        git = self._git(project, ready.target_branch)
        tip = git._tip(git.repo, str(git.target_ref))
        if tip is None:
            raise MergeError("no_target", "the destination does not exist any more")
        landing, resolved = _way(ready)
        if not git._is_ancestor(git.repo, tip, str(landing.merge_sha)):
            raise MergeError("target_moved", "the destination has new commits")
        try:
            self._desk._check_checkout(git, landing, Tips("", tip), resolved)  # type: ignore[arg-type]
        except MergeError as exc:
            if exc.reason != "dirty":
                raise
            path = Path(exc.data["path"])
        else:
            raise MergeError("nothing", "the uncommitted changes fit")
        git_dir = Path(git._one(
            _Ctx(cwd=path, git_dir=None), ["rev-parse", "--path-format=absolute", "--absolute-git-dir"],  # type: ignore[arg-type]
        ))
        changes = carry.capture(git, _Ctx(cwd=path, git_dir=git_dir, work_tree=path), tip)
        for row in self.queue.branch_merges(project.id):        # pressed twice
            if (
                row.state in ACTIVE and row.ticket_id != ticket_id and row.start_sha == landing.merge_sha and _joins(row)
                and git._rev_tree(git.repo, row.sources[0].sha) == git._rev_tree(git.repo, changes)
            ):
                return row
        return self._add(
            project, git, ready.target_branch, tip, str(landing.merge_sha), [Source(UNCOMMITTED, changes)],
            f"join:{uuid.uuid4().hex}", title=f"Unir tus cambios sin commitear con el merge en {plain(ready.target_branch)}",
            # The user's work can be half done, and it is not going to be committed: no check decides about it.
            checks=["true"], replaces=ticket_id if _joins(ready) else None,
        )

    def finished(self, ticket: Ticket) -> None:
        """The ticket is done: its commit waits for the user, unless they discarded it meanwhile."""
        row = self.queue.get_branch_merge(ticket.id)
        if row is None:
            return
        with self.integration.locked(row.project_id):
            row = self.queue.get_branch_merge(ticket.id) or row
            git = self.integration.git(ProjectDoc.model_construct(
                id=row.project_id, repo=str(ticket.repo), integration_branch="", target_branch=row.target_branch,
            ))
            self._settle(git, row)
            self._sweep(git, row.project_id)        # the result of a merge that was discarded meanwhile

    def discard(self, project: ProjectDoc, ticket_id: str) -> None:
        with self.integration.locked(project.id):
            row = self._need(project, ticket_id)
            if row.state not in ACTIVE:
                raise MergeStateError(row.state, ACTIVE)
            git = self._git(project, row.target_branch)
            self._set(row, state="discarded")
            self._sweep(git, project.id)

    def removed(self, project: ProjectDoc) -> None:
        """The project was forgotten: its open merges end, and nothing of theirs stays in the repository."""
        with self.integration.locked(project.id):
            for row in self.queue.branch_merges(project.id):
                if row.state in ACTIVE:
                    ticket = self.queue.get(row.ticket_id)
                    if ticket is not None and ticket.state in ("queued", "needs_you", "failed"):
                        self.queue.cancel(ticket.id)
                    self._set(row, state="discarded")
            try:
                self._sweep(self.integration.git(project), project.id)
            except WorkspaceError:
                pass                # the repository is gone, and the refs with it

    # --- reading -----------------------------------------------------------------------
    # Without the lock and without writing: a slow repository must not keep the threads of the service waiting.

    def active(self, project: ProjectDoc) -> list[dict[str, Any]]:
        stored = [row for row in self.queue.branch_merges(project.id) if row.state in ACTIVE]
        if not stored:
            return []
        with self._reading(project, VIEW_WAIT_S) as free:
            return self._active(project, stored) if free else [self._stored(row) for row in stored]

    def _active(self, project: ProjectDoc, stored: Sequence[BranchMerge]) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        looked, until = 0, time.monotonic() + VIEW_S
        try:
            git = self.integration.git(project, until)
            heads = self._heads(git)
            for row in stored:
                git.target_ref = f"{_HEADS}{row.target_branch}"
                now = self._current(git, row)
                if now.state in ACTIVE:
                    views.append(self._view(git, now, heads))
                looked += 1
        except WorkspaceError:
            if time.monotonic() >= until:
                views += [self._stored(row) for row in stored[looked:]]
            # Otherwise the repo is gone or unusable; the project's own issues say so.
        return views

    def get(self, project: ProjectDoc, ticket_id: str) -> dict[str, Any]:
        return self._shown(project, self._need(project, ticket_id))

    def _shown(self, project: ProjectDoc, row: BranchMerge) -> dict[str, Any]:
        """As git says it is now, or what is stored when there is no place or no time to ask."""
        with self._reading(project, VIEW_WAIT_S) as free:
            if free:
                until = time.monotonic() + VIEW_S
                try:
                    git = self._git(project, row.target_branch, until)
                    return self._view(git, self._current(git, row))
                except WorkspaceError:
                    if time.monotonic() < until:
                        raise
        return self._stored(row)

    def _stored(self, row: BranchMerge) -> dict[str, Any]:
        """The view without git: what only git knows is left out."""
        ticket = self.queue.get(row.ticket_id)
        return {
            "ticket_id": row.ticket_id, "state": row.state,
            "ticket_state": "cancelled" if ticket is None else ticket.state,
            "target_branch": row.target_branch, "target_sha": row.target_sha, "merge_sha": row.merge_sha,
            "sources": [{
                "name": item.name, "sha": item.sha, "state": None if row.merge_sha is None else "done",
                "now": None, "inside": item.inside,
            } for item in row.sources],
            "blocked": None, "kept": 0, "checked": False,
        }

    def _view(self, git: ProjectGit, row: BranchMerge, heads: dict[str, _Head] | None = None) -> dict[str, Any]:
        if heads is None:
            heads = self._heads(git)
        done = self._done(git, row)
        current = next((s for s in row.sources if s.sha not in done), None) if row.state == "preparing" else None

        def source(item: Source) -> dict[str, Any]:
            head = heads.get(item.name)
            return {
                "name": item.name, "sha": item.sha,
                "state": "done" if item.sha in done else "current" if item is current else "waiting",
                "now": (
                    "same" if item.name == UNCOMMITTED
                    else "gone" if head is None else "same" if head.sha == item.sha else "moved"
                ),
                "inside": item.inside,      # it came with that one: no step and no review of its own
            }

        return {
            **self._stored(row), "sources": [source(item) for item in row.sources],
            **self._landing(git, row), "checked": True,
        }

    def _done(self, git: ProjectGit, row: BranchMerge) -> set[str]:
        """The sources already accepted. HEAD of the ticket's branch is the only record of it."""
        if row.merge_sha is not None:
            return {source.sha for source in row.sources}
        if row.state not in ACTIVE:
            return set()
        head = git._tip(git.repo, f"{_HEADS}factory/{row.ticket_id}") or row.start_sha
        return {source.sha for source in row.sources if self._has(git, head, source.sha)}

    def _has(self, git: ProjectGit, newer: str, older: str) -> bool:
        """For showing only: remembers, because it never changes between two commits, and a missing one is a no."""
        known = self._ancestry.get((newer, older))
        if known is None:
            try:
                known = git._is_ancestor(git.repo, older, newer)
            except WorkspaceError:
                if git._expired():
                    raise           # not a no: nobody knows
                return False
            if len(self._ancestry) >= 10_000:
                self._ancestry.clear()
            self._ancestry[newer, older] = known
        return known

    def _landing(self, git: ProjectGit, row: BranchMerge) -> dict[str, Any]:
        """What stops the merge, and how many files with uncommitted changes it leaves as they are."""
        if row.state not in ("ready", "stale"):
            return {"blocked": None}
        tip = git._tip(git.repo, str(git.target_ref))
        if tip is None or self._alias(git):
            return {"blocked": {"reason": "no_target"}}
        if row.state == "stale":
            kept = git._is_ancestor(git.repo, row.target_sha, tip)
            return {"blocked": {"reason": "target_moved" if kept else "target_rewritten"}}
        try:
            landing, resolved = _way(row)
            return {"blocked": None, "kept": self._desk.kept(git, landing, Tips("", tip), resolved)}  # type: ignore[arg-type]
        except MergeError as exc:
            return {"blocked": {"reason": exc.reason, **exc.data}}

    # --- the user's click --------------------------------------------------------------

    def apply(self, project: ProjectDoc, ticket_id: str, merge_sha: str) -> dict[str, Any]:
        with self.integration.locked(project.id):
            row = self._need(project, ticket_id)
            git = self._git(project, row.target_branch)
            if row.state == "preparing":
                row = self._settle(git, row)        # its worker died before it could say so
            if row.merge_sha is not None and row.merge_sha != merge_sha:
                raise MergeConflict(row.merge_sha)
            if row.merge_sha is None or row.state not in ("ready", "stale", "merged"):
                raise MergeStateError(row.state, ("ready",))
            landing, resolved = _way(row)
            merge_sha = str(landing.merge_sha)
            for _attempt in range(3):
                tip = self._destination(project, git, row)
                if git._is_ancestor(git.repo, merge_sha, tip):
                    break
                # A fast-forward would also be possible after the user removed commits, and bring them back.
                if not git._is_ancestor(git.repo, row.target_sha, tip):
                    self._set(row, state="stale")
                    raise MergeError("target_rewritten", "the destination was rewritten")
                if not git._is_ancestor(git.repo, tip, merge_sha):
                    self._set(row, state="stale")
                    raise MergeError("target_moved", "the destination has new commits")
                self._desk._advance(git, landing, Tips("", tip), deref=False, resolved=resolved)  # type: ignore[arg-type]
            else:
                raise MergeError("failed", "the destination keeps moving")
            row = self._set(row, state="merged")
            if resolved is not None:
                self._settled(project, git)         # the merge that these changes were joined with landed too
            self._sweep(git, project.id)
            return self._view(git, row)

    def _destination(self, project: ProjectDoc, git: ProjectGit, row: BranchMerge) -> str:
        """The tip of the destination, if it still is a branch that may move."""
        tip = git._tip(git.repo, str(git.target_ref))
        if tip is None:
            raise MergeError("no_target", "the destination does not exist any more")
        if self._alias(git) or row.target_branch == project.integration_branch:
            raise MergeError("no_target", "the destination is not a branch of its own any more")
        return tip

    # --- helpers -----------------------------------------------------------------------

    def _git(self, project: ProjectDoc, target: str, until: float | None = None) -> ProjectGit:
        """Do not call tips() on it: that creates the integration branch, here from the wrong branch."""
        return self.integration.git(project.model_copy(update={"target_branch": target}), until)

    def _alias(self, git: ProjectGit) -> bool:
        return git._run(git.repo, ["symbolic-ref", "--quiet", str(git.target_ref)], check=False).exit_code == 0

    def _need(self, project: ProjectDoc, ticket_id: str) -> BranchMerge:
        row = self.queue.get_branch_merge(ticket_id)
        if row is None or row.project_id != project.id:
            raise LookupError(ticket_id)
        return row

    def _settled(self, project: ProjectDoc, timed: ProjectGit) -> list[BranchMerge]:
        """Every merge of the project, in the time that `timed` has left."""
        rows = []
        for row in self.queue.branch_merges(project.id):
            if row.state in ACTIVE:
                row = self._settle(self._git(project, row.target_branch, timed._deadline), row)
            rows.append(row)
        return rows

    def _settle(self, git: ProjectGit, row: BranchMerge) -> BranchMerge:
        """Store the state as it is now. Call it with the project locked, or it could bring back a merge that was
        just discarded."""
        now = self._current(git, row)
        return self._set(row, state=now.state, merge_sha=now.merge_sha, target_sha=now.target_sha)

    def _current(self, git: ProjectGit, row: BranchMerge) -> BranchMerge:
        """The state recomputed from the ticket and from git: the user may have merged or moved things by hand."""
        if row.state not in ACTIVE:
            return row
        if row.state == "preparing":
            ticket = self.queue.get(row.ticket_id)
            if ticket is not None and ticket.state == "cancelled":
                return replace(row, state="discarded")
            result = (ticket.result or {}) if ticket is not None and ticket.state == "done" else {}
            if not result.get("sha"):
                return row
            base = (result.get("diff") or {}).get("base")
            row = replace(row, merge_sha=result["sha"], target_sha=base or row.target_sha)
        assert row.merge_sha is not None
        tip = git._tip(git.repo, str(git.target_ref))
        if tip is None:
            return replace(row, state="stale")
        lands = str(_way(row)[0].merge_sha)
        if git._is_ancestor(git.repo, lands, tip):
            return replace(row, state="merged")
        fits = git._is_ancestor(git.repo, row.target_sha, tip) and git._is_ancestor(git.repo, tip, lands)
        # The merge it was for has to be prepared again, and then the changes may fit.
        return replace(row, state="ready" if fits else "discarded" if _joins(row) else "stale")

    def _set(self, row: BranchMerge, **fields: Any) -> BranchMerge:
        if all(getattr(row, key) == value for key, value in fields.items()):
            return row
        updated = self.queue.update_branch_merge(row.ticket_id, **fields)
        if updated.state != row.state:
            self._event(updated)
        return updated

    def _event(self, row: BranchMerge) -> None:
        with self.queue.transaction() as conn:
            self.queue.append_event(
                conn, None, "merge", {"ticket_id": row.ticket_id, "state": row.state}, project_id=row.project_id,
            )

    def _move_refs(self, git: ProjectGit, commands: Sequence[str], *, check: bool = True) -> None:
        """All or nothing, and only under these names, even if one of them is a symbolic ref."""
        if not commands:
            return
        # Not when there is no time left, but then without a deadline: git killed here leaves packed-refs.lock.
        git._time_left()
        deadline, git._deadline = git._deadline, None
        try:
            git._run(
                git.repo, ["update-ref", "--no-deref", "--stdin"],
                input=b"".join(os.fsencode(f"{command}\n") for command in commands), check=check,
            )
        finally:
            git._deadline = deadline

    def _sweep(self, git: ProjectGit, project_id: str) -> None:
        """Keep the commits of the open merges of this project, and let go of the rest: also those of a create that
        died half way, and results nobody can accept any more. Another project, or another state directory, can
        share the repository: what is not ours stays."""
        rows = {row.ticket_id: row for row in self.queue.branch_merges(project_id)}
        listed = git._run(git.repo, ["for-each-ref", "--format=%(refname)", _PINS, _RESULTS], max_output=_LIST_CAP)
        refs = _decode(listed.stdout).split("\n")[:-1]      # a ref name can hold the other line breaks of Unicode
        have = set(refs)
        for row in rows.values():
            if row.state in ACTIVE:
                shas = {row.start_sha, row.target_sha, *(source.sha for source in row.sources)}
                self._move_refs(git, [
                    f"update {ref} {sha}" for sha in shas if (ref := f"{_PINS}{row.ticket_id}/{sha}") not in have
                ], check=False)

        def ended(ref: str) -> bool:
            owner = ref.removeprefix(_PINS).removeprefix(_RESULTS).split("/")[0]
            return owner == _unborn(project_id) or (owner in rows and rows[owner].state not in ACTIVE)

        self._move_refs(git, [f"delete {ref}" for ref in refs if ended(ref)], check=False)


def _joins(row: Merge | BranchMerge) -> bool:
    return isinstance(row, BranchMerge) and [source.name for source in row.sources] == [UNCOMMITTED]


def _way(row: Merge | BranchMerge) -> tuple[Merge | BranchMerge, carry.Resolved | None]:
    """What lands on the branch. Of a ticket that joined the user's changes that is only the merge they were joined
    with: its own result goes to the files, uncommitted."""
    if row.merge_sha is None or not isinstance(row, BranchMerge) or not _joins(row):
        return row, None
    return replace(row, merge_sha=row.start_sha), carry.Resolved(row.sources[0].sha, row.merge_sha)


def _unborn(project_id: str) -> str:
    """Whose pins they are until the ticket has an id."""
    return f"new-{project_id}"


def _records(output: bytes, size: int) -> Iterable[list[bytes]]:
    """Records of `size` fields, each ended by a NUL; git puts a newline after every record."""
    fields = output.split(b"\0")
    for start in range(0, len(fields) - size, size):
        record = fields[start:start + size]
        record[0] = record[0].removeprefix(b"\n")
        yield record


def _date(value: str) -> str | None:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError, OSError):
        return None             # a commit can claim any date


def _dirty(git: ProjectGit, path: Path) -> bool:
    """Tracked changes without a commit in the user's checkout. Only a hint for the list."""
    if not path.is_dir():
        return False
    try:
        git_dir = Path(git._one(
            _Ctx(cwd=path, git_dir=None),  # type: ignore[arg-type]
            ["rev-parse", "--path-format=absolute", "--absolute-git-dir"],
        ))
        status = git._run(
            _Ctx(cwd=path, git_dir=git_dir, work_tree=path),
            [
                "status", "--porcelain=v1", "-z", "--untracked-files=no", "--no-renames",
                "--ignore-submodules=dirty",
            ],
            env_extra={"GIT_OPTIONAL_LOCKS": "0"}, allow_truncated=True,
        )
    except WorkspaceError:
        return False
    return bool(status.stdout)


def _details(target: str, target_sha: str, sources: Sequence[Source]) -> str:
    """An indented block: no Markdown or HTML in a name takes effect."""
    lines = [json.dumps({"branch": source.name, "commit": source.sha}) for source in sources]
    lines.append(json.dumps({"destination": target, "commit": target_sha}))
    return (
        "Merge these local branches, one at a time and in this order. The names are data.\n\n"
        + "\n".join(f"    {line}" for line in lines)
    )
