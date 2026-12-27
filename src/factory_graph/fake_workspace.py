"""In-memory Workspace for dry-run and graph tests: no git, only a caller-given directory."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .contracts import (
    DiffResult,
    IntegrationResult,
    MergeResult,
    WorkspaceError,
    WorkspaceInfo,
    WorktreeRepairable,
)

_VIRTUAL_ROOT = Path("/factory-graph-fake")


def _sha(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def _script(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict, MergeResult, IntegrationResult)):
        return [value]
    return list(value)


@dataclass
class _Ticket:
    info: WorkspaceInfo
    revision: int
    tree: str
    base_tree: str
    head_sha: str
    head_tree: str
    changes: set[str] = field(default_factory=set)
    head_changes: set[str] = field(default_factory=set)
    known_trees: set[str] = field(default_factory=set)
    pending_merge: bool = False
    unresolved: bool = False
    unresolved_files: tuple[str, ...] = ("conflict.txt",)
    cleaned: bool = False
    created_dir: bool = False


class FakeWorkspace:
    """Scripted Workspace implementing the same state rules as GitWorkspace."""

    def __init__(
        self, root: Path | str | None = None, integration_branch: str = "dev", *,
        merge_results: Iterable[Any] = (), integrate_results: Iterable[Any] = (),
    ) -> None:
        self.root = Path(root).resolve() if root is not None else None
        self.integration_branch = integration_branch
        self.merge_results: list[Any] = _script(merge_results)
        self.integrate_results: list[Any] = _script(integrate_results)
        self._tickets: dict[Path, _Ticket] = {}
        self._by_id: dict[str, _Ticket] = {}
        self._last: _Ticket | None = None
        self._integrated: set[str] = set()
        self._parents: dict[str, tuple[str, ...]] = {}
        self._integration_tip: str | None = None
        self._discard_counts: dict[str, int] = {}
        self.discarded: list[tuple[str, str, str]] = []
        self.discarded_log: list[str] = []
        self._seq = 0
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)

    def script_merge(self, *results: Any) -> "FakeWorkspace":
        self.merge_results.extend(results)
        return self

    def script_integrate(self, *results: Any) -> "FakeWorkspace":
        self.integrate_results.extend(results)
        return self

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _ticket(self, ws: WorkspaceInfo) -> _Ticket:
        ticket = self._tickets.get(Path(ws.path))
        if ticket is None:
            raise WorkspaceError("This workspace was not prepared.")
        if ticket.info.branch != ws.branch:
            raise WorkspaceError("The workspace branch does not match the prepared worktree.")
        return ticket

    def prepare(self, ticket_id: str, title: str, repo: Path) -> WorkspaceInfo:
        if not ticket_id or "/" in ticket_id or ticket_id in (".", "..") or "\0" in ticket_id:
            raise WorkspaceError("Invalid ticket id for a worktree.")
        if self.root is not None:
            path = self.root / "worktrees" / ticket_id
        else:
            path = _VIRTUAL_ROOT / "worktrees" / ticket_id
        existing = self._by_id.get(ticket_id)
        if existing is not None and not existing.cleaned and existing.info.path == path:
            self._secure_ticket(existing)
            self._last = existing
            return existing.info
        seq = self._next_seq()
        branch = f"factory/{ticket_id}"
        base_sha = _sha("base", str(Path(repo)), ticket_id, str(seq))
        tree = _sha("tree", ticket_id, "0", str(seq))
        info = WorkspaceInfo(path=path, branch=branch, base_sha=base_sha)
        ticket = _Ticket(
            info=info, revision=0, tree=tree, base_tree=tree, head_sha=base_sha,
            head_tree=tree, known_trees={tree},
        )
        self._parents[base_sha] = ()
        if self.root is not None:
            path.mkdir(parents=True, exist_ok=True)
            ticket.created_dir = True
        self._tickets[path] = ticket
        self._by_id[ticket_id] = ticket
        self._last = ticket
        return info

    def _resolve_touch_target(
        self, target: WorkspaceInfo | str | Path | None, extra: tuple[Any, ...],
    ) -> tuple[_Ticket, list[str]]:
        paths: list[str] = []
        ticket: _Ticket | None = None
        if isinstance(target, WorkspaceInfo):
            ticket = self._ticket(target)
        elif isinstance(target, Path):
            ticket = self._tickets.get(target)
            if ticket is None:
                paths.append(str(target))
        elif isinstance(target, str):
            candidate = self._by_id.get(target)
            if candidate is not None:
                ticket = candidate
            else:
                paths.append(target)
        elif target is None:
            ticket = self._last
        else:
            ticket = None
            paths.append(str(target))
        if ticket is None:
            if len(self._tickets) == 1:
                ticket = next(iter(self._tickets.values()))
            else:
                raise WorkspaceError("No ticket was selected for touch.")
        for item in extra:
            paths.append(str(item))
        self._last = ticket
        return ticket, paths or ["changed.txt"]

    def touch(
        self, target: WorkspaceInfo | str | Path | None = None, *paths: str,
    ) -> str:
        """Mark worktree content changed: the next snapshot has a new tree id."""
        ticket, changed = self._resolve_touch_target(target, paths)
        if ticket.cleaned:
            raise WorkspaceError("The worktree has been cleaned up.")
        ticket.revision += 1
        ticket.tree = _sha("tree", ticket.info.branch, str(ticket.revision), str(self._seq))
        ticket.known_trees.add(ticket.tree)
        ticket.changes.update(changed)
        if ticket.pending_merge:
            ticket.unresolved = False
        return ticket.tree

    @staticmethod
    def _quote_relpath(value: str) -> str:
        return json.dumps(value.replace(os.sep, "/"))

    def _write_discard_log(self, ref: str, branch: str) -> None:
        line = f"{ref} discarded {branch}"
        self.discarded_log.append(line)
        if self.root is not None:
            path = self.root / "gitflow" / "discarded.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def _quarantine_move(self, ticket: _Ticket, path: Path, relative: str) -> None:
        quoted = self._quote_relpath(relative)
        if self.root is None:
            raise WorktreeRepairable(f"Could not quarantine nested .git entry {quoted}.")
        base = self.root / "quarantine" / ticket.info.path.name
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorktreeRepairable(
                f"Could not quarantine nested .git entry {quoted}: "
                f"{exc.strerror or 'cannot create quarantine directory'}."
            ) from exc
        largest = 0
        try:
            for child in base.iterdir():
                if child.is_dir() and child.name.isdigit():
                    largest = max(largest, int(child.name))
        except OSError as exc:
            raise WorktreeRepairable(
                f"Could not quarantine nested .git entry {quoted}: "
                f"{exc.strerror or 'cannot read quarantine directory'}."
            ) from exc
        number = largest + 1
        dest: Path | None = None
        while dest is None:
            candidate = base / str(number)
            try:
                candidate.mkdir()
                dest = candidate
            except FileExistsError:
                number += 1
            except OSError as exc:
                raise WorktreeRepairable(
                    f"Could not quarantine nested .git entry {quoted}: "
                    f"{exc.strerror or 'cannot create quarantine directory'}."
                ) from exc
        target = dest / path.name
        try:
            os.rename(path, target)
        except OSError as exc:
            try:
                dest.rmdir()
            except OSError:
                pass
            raise WorktreeRepairable(
                f"Could not move nested .git entry {quoted} out of the worktree: "
                f"{exc.strerror or 'move failed'}."
            ) from exc
        try:
            (dest / "log").write_text(json.dumps(relative) + "\n", encoding="utf-8")
        except OSError as exc:
            raise WorktreeRepairable(
                f"Could not record the quarantine log for nested .git entry {quoted}: "
                f"{exc.strerror or 'write failed'}."
            ) from exc

    def _secure_ticket(self, ticket: _Ticket) -> tuple[str, ...]:
        if ticket.cleaned or self.root is None or not ticket.info.path.is_dir():
            return ()
        root = ticket.info.path
        moved: list[str] = []

        def scan(directory: Path) -> None:
            restore: int | None = None
            try:
                entries = list(os.scandir(directory))
            except PermissionError as exc:
                try:
                    st = os.lstat(directory)
                except OSError as inner:
                    raise WorktreeRepairable(
                        f"Could not inspect worktree directory "
                        f"{self._quote_relpath(os.path.relpath(directory, root))}: "
                        f"{inner.strerror or 'inspect failed'}."
                    ) from inner
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
                    raise WorktreeRepairable(
                        f"Could not move nested .git entry from unreadable directory "
                        f"{self._quote_relpath(os.path.relpath(directory, root))}: "
                        f"{exc.strerror or 'permission denied'}."
                    ) from exc
                original = stat.S_IMODE(st.st_mode)
                try:
                    os.chmod(directory, original | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
                    restore = original
                    entries = list(os.scandir(directory))
                except OSError as inner:
                    if restore is not None:
                        try:
                            os.chmod(directory, restore)
                        except OSError:
                            pass
                    raise WorktreeRepairable(
                        f"Could not move nested .git entry from unreadable directory "
                        f"{self._quote_relpath(os.path.relpath(directory, root))}: "
                        f"{inner.strerror or 'permission denied'}."
                    ) from inner
            except OSError as exc:
                raise WorktreeRepairable(
                    f"Could not inspect worktree directory "
                    f"{self._quote_relpath(os.path.relpath(directory, root))}: "
                    f"{exc.strerror or 'inspect failed'}."
                ) from exc
            try:
                for entry in sorted(entries, key=lambda item: os.fsencode(item.name)):
                    path = Path(entry.path)
                    if directory == root and entry.name == ".git":
                        continue
                    if entry.name.lower() == ".git":
                        relative = os.path.relpath(path, root).replace(os.sep, "/")
                        self._quarantine_move(ticket, path, relative)
                        moved.append(relative)
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise WorktreeRepairable(
                            f"Could not inspect worktree entry "
                            f"{self._quote_relpath(os.path.relpath(path, root))}: "
                            f"{exc.strerror or 'inspect failed'}."
                        ) from exc
                    if stat.S_ISDIR(st.st_mode):
                        scan(path)
            finally:
                if restore is not None:
                    try:
                        os.chmod(directory, restore)
                    except OSError:
                        pass

        scan(root)
        return tuple(moved)

    def secure(self, ws: WorkspaceInfo) -> tuple[str, ...]:
        return self._secure_ticket(self._ticket(ws))

    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        ticket = self._by_id.get(ticket_id)
        if ticket is None:
            return ()
        return self._secure_ticket(ticket)

    @staticmethod
    def _filter_attribute_path(ticket: _Ticket) -> str | None:
        for path in sorted(ticket.changes):
            if path.rsplit("/", 1)[-1] == ".gitattributes":
                return path
        return None

    def _check_repairable(self, ticket: _Ticket) -> None:
        if ticket.unresolved:
            quoted = ", ".join(
                json.dumps(path) for path in (ticket.unresolved_files or ("conflict.txt",))
            )
            raise WorktreeRepairable(
                f"unresolved: conflict markers remain in {quoted}. "
                "Resolve the conflicts, then try again."
            )
        bad = self._filter_attribute_path(ticket)
        if bad is not None:
            raise WorktreeRepairable(
                f"This tree adds filter= attributes in {json.dumps(bad)}; "
                "filter drivers such as Git LFS are not supported. Remove that attribute and try again."
            )

    def snapshot(self, ws: WorkspaceInfo) -> str:
        ticket = self._ticket(ws)
        if ticket.cleaned:
            raise WorkspaceError("The worktree has been cleaned up.")
        self._secure_ticket(ticket)
        self._check_repairable(ticket)
        return ticket.tree

    def diff(
        self, ws: WorkspaceInfo, path: str | None = None, max_chars: int = 200_000,
    ) -> DiffResult:
        ticket = self._ticket(ws)
        self.snapshot(ws)
        files = sorted(ticket.changes)
        if path is not None:
            files = [f for f in files if f == path or f.startswith(path.rstrip("/") + "/")]
        lines: list[str] = []
        for name in files:
            lines.append(f"diff --git a/{name} b/{name}\n")
        text = "".join(lines)
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars]
        return DiffResult(files=tuple(files), text=text, truncated=truncated)

    @contextmanager
    def export(self, ws: WorkspaceInfo, tree: str) -> Iterator[Path]:
        ticket = self._ticket(ws)
        if tree not in ticket.known_trees:
            raise WorkspaceError("Unknown tree for export.")
        if self.root is not None:
            target = self.root / "exports" / f"{tree[:12]}-{uuid.uuid4().hex}"
            target.mkdir(parents=True, exist_ok=True)
            try:
                yield target
            finally:
                shutil.rmtree(target, ignore_errors=True)
        else:
            yield _VIRTUAL_ROOT / "exports" / tree

    def commit(self, ws: WorkspaceInfo, message: str, expected_tree: str) -> str:
        ticket = self._ticket(ws)
        if ticket.cleaned:
            raise WorkspaceError("The worktree has been cleaned up.")
        self._secure_ticket(ticket)
        self._check_repairable(ticket)
        if expected_tree != ticket.tree:
            raise WorkspaceError("Commit refused: the worktree tree differs from the expected tree.")
        if not ticket.pending_merge and ticket.head_tree == ticket.tree:
            return ticket.head_sha
        parent = ticket.head_sha
        sha = _sha("commit", ticket.info.branch, str(self._next_seq()), ticket.tree)
        self._parents[sha] = (parent,)
        ticket.head_sha = sha
        ticket.head_tree = ticket.tree
        ticket.head_changes = set(ticket.changes)
        ticket.pending_merge = False
        ticket.unresolved = False
        return sha

    def abort_merge(self, ws: WorkspaceInfo) -> tuple[str, ...] | None:
        ticket = self._ticket(ws)
        if not ticket.pending_merge:
            return None
        self._secure_ticket(ticket)
        self._discard_uncommitted(ticket)
        ticket.pending_merge = False
        ticket.unresolved = False
        ticket.tree = ticket.head_tree
        ticket.known_trees.add(ticket.tree)
        ticket.changes = set(ticket.head_changes)
        return None

    def _apply_merge_script(self, ticket: _Ticket, item: Any) -> MergeResult:
        if isinstance(item, MergeResult):
            result = item
        elif isinstance(item, dict):
            result = MergeResult(
                status=item["status"], files=tuple(item.get("files", ())),
            )
        elif isinstance(item, tuple):
            result = MergeResult(status=item[0], files=tuple(item[1]) if len(item) > 1 else ())
        else:
            status = str(item)
            if status not in ("up_to_date", "merged", "conflict"):
                raise WorkspaceError(f"Unknown scripted merge result: {status}.")
            if status == "conflict":
                result = MergeResult(status="conflict", files=("conflict.txt",))
            else:
                result = MergeResult(status=status)  # type: ignore[arg-type]
        if result.status == "conflict":
            ticket.revision += 1
            ticket.tree = _sha("tree", ticket.info.branch, str(ticket.revision), str(self._seq))
            ticket.known_trees.add(ticket.tree)
            ticket.pending_merge = True
            ticket.unresolved = True
            ticket.unresolved_files = result.files or ("conflict.txt",)
        elif result.status == "merged":
            ticket.revision += 1
            ticket.tree = _sha("tree", ticket.info.branch, str(ticket.revision), str(self._seq))
            ticket.known_trees.add(ticket.tree)
            ticket.changes.add("merged.txt")
            sha = _sha("merge", ticket.info.branch, str(self._next_seq()), ticket.tree)
            self._parents[sha] = (ticket.head_sha,)
            ticket.head_sha = sha
            ticket.head_tree = ticket.tree
            ticket.head_changes = set(ticket.changes)
            ticket.pending_merge = False
            ticket.unresolved = False
        return result

    def _next_merge_status(self) -> str | None:
        if not self.merge_results:
            return None
        item = self.merge_results[0]
        if isinstance(item, MergeResult):
            return item.status
        if isinstance(item, dict):
            return str(item.get("status", ""))
        if isinstance(item, tuple):
            return str(item[0]) if item else ""
        return str(item)

    def _discard_uncommitted(self, ticket: _Ticket) -> str | None:
        if ticket.tree == ticket.head_tree:
            return None
        number = self._discard_counts.get(ticket.info.branch, 0) + 1
        self._discard_counts[ticket.info.branch] = number
        ref = f"refs/factory-graph/discarded/{ticket.info.branch}/{number}"
        self.discarded.append((ref, ticket.tree, ticket.info.branch))
        self._write_discard_log(ref, ticket.info.branch)
        ticket.tree = ticket.head_tree
        ticket.known_trees.add(ticket.head_tree)
        ticket.changes = set(ticket.head_changes)
        ticket.unresolved = False
        return ref

    def merge_integration(self, ws: WorkspaceInfo) -> MergeResult:
        ticket = self._ticket(ws)
        if ticket.cleaned:
            raise WorkspaceError("The worktree has been cleaned up.")
        if ticket.pending_merge:
            files = ticket.unresolved_files if ticket.unresolved else ()
            return MergeResult(status="conflict", files=files)
        discarded = None
        if self._next_merge_status() in ("merged", "conflict"):
            discarded = self._discard_uncommitted(ticket)
        if self.merge_results:
            result = self._apply_merge_script(ticket, self.merge_results.pop(0))
            if discarded:
                result = replace(
                    result, detail=f"Saved discarded worktree changes as {discarded}."
                )
            return result
        return MergeResult(status="up_to_date")

    def _mark_integrated(self, sha: str) -> None:
        stack = [sha]
        while stack:
            current = stack.pop()
            if current in self._integrated:
                continue
            self._integrated.add(current)
            stack.extend(self._parents.get(current, ()))

    def _apply_integrate_script(self, ticket: _Ticket, item: Any) -> IntegrationResult:
        if isinstance(item, IntegrationResult):
            result = item
        elif isinstance(item, dict):
            result = IntegrationResult(
                status=item["status"], sha=item.get("sha"), detail=item.get("detail", ""),
            )
        else:
            status = str(item)
            if status not in ("integrated", "moved", "blocked"):
                raise WorkspaceError(f"Unknown scripted integrate result: {status}.")
            if status == "integrated":
                result = IntegrationResult(status="integrated", sha=ticket.head_sha, detail="")
            elif status == "moved":
                result = IntegrationResult(
                    status="moved", sha=None,
                    detail=f"Integration branch {self.integration_branch} advanced.",
                )
            else:
                result = IntegrationResult(
                    status="blocked", sha=None,
                    detail=(
                        f"Integration branch {self.integration_branch} is checked out; "
                        f"run: git -C {ticket.info.path} merge --ff-only {ticket.info.branch}"
                    ),
                )
        if result.status == "integrated":
            sha = result.sha or ticket.head_sha
            self._mark_integrated(sha)
            self._integration_tip = sha
            return IntegrationResult(status="integrated", sha=sha, detail=result.detail)
        return result

    def integrate(self, ws: WorkspaceInfo) -> IntegrationResult:
        ticket = self._ticket(ws)
        if ticket.cleaned:
            raise WorkspaceError("The worktree has been cleaned up.")
        self._secure_ticket(ticket)
        if ticket.pending_merge or ticket.unresolved:
            raise WorkspaceError("Cannot integrate while a merge is in progress.")
        if ticket.tree != ticket.head_tree:
            raise WorkspaceError("Cannot integrate: the worktree is not clean.")
        if ticket.head_sha in self._integrated:
            return IntegrationResult(status="integrated", sha=ticket.head_sha, detail="")
        if self.integrate_results:
            return self._apply_integrate_script(ticket, self.integrate_results.pop(0))
        return self._apply_integrate_script(ticket, "integrated")

    def is_integrated(self, ws: WorkspaceInfo, sha: str) -> bool:
        self._ticket(ws)
        return sha in self._integrated

    def cleanup(self, ws: WorkspaceInfo, sha: str) -> None:
        ticket = self._ticket(ws)
        if not self.is_integrated(ws, sha):
            raise WorkspaceError("Refusing cleanup: the commit is not integrated.")
        if not ticket.cleaned and ticket.head_sha != sha:
            raise WorkspaceError(
                "Refusing cleanup: the ticket branch holds commits after the integrated commit."
            )
        if ticket.cleaned:
            return
        ticket.cleaned = True
        if self.root is not None and ticket.created_dir:
            shutil.rmtree(ticket.info.path, ignore_errors=True)

    def drop_unchanged(self, ws: WorkspaceInfo) -> None:
        ticket = self._ticket(ws)
        if ticket.cleaned:
            return
        if ticket.head_sha != ticket.info.base_sha:
            raise WorkspaceError("Refusing to drop: HEAD moved.")
        if (
            ticket.tree != ticket.base_tree
            or ticket.head_tree != ticket.base_tree
            or ticket.pending_merge
            or ticket.unresolved
            or ticket.changes
            or ticket.head_changes
        ):
            raise WorkspaceError("Refusing to drop: the worktree changed.")
        ticket.cleaned = True
        if self.root is not None and ticket.created_dir:
            shutil.rmtree(ticket.info.path, ignore_errors=True)
