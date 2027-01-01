"""The user's uncommitted changes when their branch moves under them.

Git itself keeps the changes in files that a fast-forward does not touch. For the others this joins both sides the
way a merge does: what the files say now, what is staged, and the commit that lands. Nothing is written before
everything fits, and a file that changes meanwhile stops it. First of all the changes are kept under a ref, as a
commit that `git stash apply` understands.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .contracts import WorkspaceError
from .gitflow import _LIST_CAP, GitWorkspace, _Ctx, _decode

SAVED = "refs/factory-graph/uncommitted/"
_WHOLE = ("core.splitIndex=false",)         # an index that is copied must not lean on another file


class Clash(Exception):
    """Both sides changed the same lines of these files."""

    def __init__(self, files: Sequence[str]) -> None:
        super().__init__("the uncommitted changes and the merge do not fit")
        self.files = tuple(files)


class InTheWay(Exception):
    """These files of the user, which git does not track, are where the result has files."""

    def __init__(self, files: Sequence[str]) -> None:
        super().__init__("new files are already there")
        self.files = tuple(files)


class Half(WorkspaceError):
    """It failed while it wrote, and not everything could be put back. `saved` is the ref with the changes."""

    def __init__(self, message: str, saved: str) -> None:
        super().__init__(message)
        self.saved = saved


@dataclass(frozen=True)
class Resolved:
    """What DevOps made of a clash: `changes` is what `capture` gave, `result` has it joined with the merge."""
    changes: str
    result: str


@dataclass(frozen=True)
class _Joined:
    before: str         # the tracked files as they are
    after: str          # the same changes on top of the new commit
    staged: str
    staged_after: str
    commit: str         # `before`, with what was staged as its second parent: the shape of a stash
    folder: Path        # `files` is the index that matches the files on disk


def in_the_way(root: Path, name: str, tracked: set[str]) -> bool:
    """A file of the user's that git does not track, where a new one goes."""
    path = root / name
    # Outermost first: below a symlink, `is_symlink` answers for the other side.
    for parent in reversed(path.relative_to(root).parents[:-1]):
        if (root / parent).is_symlink():
            return parent.as_posix() not in tracked
    if os.path.lexists(path):
        if path.is_dir() and not path.is_symlink():
            prefix = name + "/"
            if not any(item.startswith(prefix) for item in tracked):
                return True
            for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
                for filename in filenames:
                    full = Path(dirpath) / filename
                    rel = full.relative_to(root).as_posix()
                    if rel not in tracked:
                        return True
                for dirname in dirnames:
                    full = Path(dirpath) / dirname
                    if full.is_symlink():
                        rel = full.relative_to(root).as_posix()
                        if rel not in tracked:
                            return True
            return False
        return name not in tracked
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_file():
            rel = parent.relative_to(root).as_posix()
            return rel not in tracked
    return False


def _names(git: GitWorkspace, at: _Ctx, old: str, new: str, kind: str, env: dict[str, str]) -> list[str]:
    result = git._run(
        at, ["diff-tree", "-r", "-z", "--name-only", "--no-renames", f"--diff-filter={kind}", old, new],
        env_extra=env, max_output=_LIST_CAP,
    )
    return [_decode(name) for name in result.stdout.split(b"\0") if name]


def _copy_index(real: Path, to: Path) -> None:
    stat = real.stat()
    shutil.copyfile(real, to)
    os.utime(to, ns=(stat.st_atime_ns, stat.st_mtime_ns))      # git compares the times of the files with this one


def _as_it_is(git: GitWorkspace, at: _Ctx, index: Path, env: dict[str, str]) -> str:
    """The tree of the tracked files. `index` ends as the index that matches them."""
    assert at.git_dir is not None
    _copy_index(at.git_dir / "index", index)
    files = {**env, "GIT_INDEX_FILE": str(index)}
    # Not `add -u`: in every submodule it runs `git status`, with the programs that the submodule's own config names.
    for kind, how in (("D", "--force-remove"), ("d", "--add")):
        names = git._run(
            at, ["diff-files", "--name-only", "-z", "--ignore-submodules=dirty", f"--diff-filter={kind}"],
            env_extra=files, conf=_WHOLE, max_output=_LIST_CAP,
        ).stdout
        git._run(at, ["update-index", how, "-z", "--stdin"], input=names, env_extra=files, conf=_WHOLE)
    return git._one(at, ["write-tree"], env_extra=files)


def _commit(git: GitWorkspace, at: _Ctx, tree: str, parents: Sequence[str], env: dict[str, str]) -> str:
    flags = [flag for parent in parents for flag in ("-p", parent)]
    return git._one(
        at, ["commit-tree", tree, *flags, "-m", "factory-graph: uncommitted changes"],
        conf=git._identity_conf(at), env_extra=env,
    )


def capture(git: GitWorkspace, at: _Ctx, old: str) -> str:
    """A commit on `old` with the tracked files as they are. Nothing of the user's moves."""
    with tempfile.TemporaryDirectory(prefix="carry-", dir=git._tmp_dir) as made:
        return _commit(git, at, _as_it_is(git, at, Path(made) / "files", {}), [old], {})


@contextmanager
def _join(
    git: GitWorkspace, at: _Ctx, old: str, new: str, both: Sequence[str], resolved: Resolved | None, *, preview: bool,
) -> Iterator[_Joined]:
    """`both`: the files that the two sides changed. A preview leaves no object in the repository."""
    assert at.git_dir is not None
    with tempfile.TemporaryDirectory(prefix="carry-", dir=git._tmp_dir) as made:
        folder = Path(made)
        env: dict[str, str] = {}
        if preview:
            objects = git._one(at, ["rev-parse", "--path-format=absolute", "--git-path", "objects"])
            (folder / "objects").mkdir()
            env = {
                "GIT_OBJECT_DIRECTORY": str(folder / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": '"' + objects.replace("\\", "\\\\").replace('"', '\\"') + '"',
            }
        attributes = git._run(
            at, ["check-attr", "--stdin", "-z", "filter"], input=b"".join(os.fsencode(f) + b"\0" for f in both),
            max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        filtered = [
            _decode(attributes[i]) for i in range(0, len(attributes) - 2, 3)
            if attributes[i + 2] not in (b"unspecified", b"unset")
        ]
        if filtered:                        # the factory runs no filter driver, so it cannot read these
            raise WorkspaceError(f"These files use filter= attributes: {', '.join(filtered[:5])}.")
        _copy_index(at.git_dir / "index", folder / "staged")
        staged = git._one(at, ["write-tree"], env_extra={**env, "GIT_INDEX_FILE": str(folder / "staged")})
        before = _as_it_is(git, at, folder / "files", env)

        def merged(ours: str, theirs: str) -> str:
            result = git._run(
                at, ["merge-tree", "--write-tree", "--no-messages", "--name-only", "-z", ours, theirs],
                ok=(0, 1), env_extra=env, max_output=_LIST_CAP,
            )
            tree, *names = result.stdout.split(b"\0")
            if result.exit_code == 1:
                raise Clash(list(dict.fromkeys(_decode(name) for name in names if name)) or both)
            return _decode(tree)

        index_commit = _commit(git, at, staged, [old], env)
        kept = _commit(git, at, before, [old, index_commit], env)
        # The parent of the changes is the base of both sides: where they started, or what DevOps already joined.
        if resolved is None:
            after = merged(new, _commit(git, at, before, [old], env))
        else:
            after = merged(resolved.result, _commit(git, at, before, [resolved.changes], env))
        if added := _names(git, at, before, after, "A", env):
            listed = git._run(at, ["ls-tree", "-r", "-z", "--name-only", before], env_extra=env, max_output=_LIST_CAP)
            tracked = {_decode(name) for name in listed.stdout.split(b"\0") if name}
            # Git replaces ignored files without a word, and stops at the others only when it is about to write.
            if there := [name for name in added if in_the_way(at.cwd, name, tracked)]:
                raise InTheWay(there)
        if staged == git._rev_tree(at, old):
            staged_after = git._rev_tree(at, new)
        else:
            try:
                staged_after = merged(new, index_commit)
            except Clash:
                if resolved is None:
                    raise
                staged_after = git._rev_tree(at, new)       # all of it stays in the files, nothing staged
        yield _Joined(before, after, staged, staged_after, kept, folder)


def check(
    git: GitWorkspace, at: _Ctx, old: str, new: str, both: Sequence[str], resolved: Resolved | None = None,
) -> None:
    """Raises Clash or InTheWay when the changes do not fit on the new commit."""
    with _join(git, at, old, new, both, resolved, preview=True):
        pass


def _save(git: GitWorkspace, at: _Ctx, owner: str, commit: str) -> str:
    for number in range(1, 1000):
        ref = f"{SAVED}{owner}/{number}"
        if git._update_ref(at, ref, commit, "0" * len(commit)).exit_code == 0:
            return ref
    raise WorkspaceError("Could not keep a copy of the uncommitted changes.")


def _write(path: Path, content: bytes, mode: int) -> None:
    """Whole or not at all. The caller holds the lock of the index."""
    temp = path.with_name(f"{path.name}.factory-{os.urandom(8).hex()}")
    try:
        with open(temp, "xb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _put_back(git: GitWorkspace, at: _Ctx, joined: _Joined) -> None:
    """After git failed while it wrote the files: leave them as they were. What is neither the start of what git
    was writing nor missing is an edit of the user's from this same moment, and stays. The disk can be full, so
    nothing is written before something is deleted."""
    files = {"GIT_INDEX_FILE": str(joined.folder / "files")}        # git only writes it after all the files
    added = _names(git, at, joined.before, joined.after, "A", {})
    gone = set(_names(git, at, joined.before, joined.after, "D", {}))
    listed = git._run(
        at, ["diff-files", "--name-only", "-z", "--ignore-submodules=dirty"],
        env_extra=files, conf=_WHOLE, max_output=_LIST_CAP,
    ).stdout
    other = {_decode(name) for name in listed.split(b"\0") if name}
    changed = [name for name in _names(git, at, joined.before, joined.after, "a", {}) if name in other]
    top = at.cwd.resolve()

    def reached(name: str) -> bool:         # not behind a link, where git does not write
        return (at.cwd / name).parent.resolve() == top / Path(name).parent

    def from_git(name: str) -> bool:
        path = at.cwd / name
        link = path.is_symlink()
        if name in gone or not reached(name) or not (link or path.is_file()):
            return False
        whole = git._run(
            at, ["cat-file", "blob" if link else "--filters", f"{joined.after}:{name}"], max_output=_LIST_CAP,
        ).stdout
        return whole == os.fsencode(os.readlink(path)) if link else whole.startswith(path.read_bytes())

    for name in [name for name in (*added, *changed) if from_git(name)]:
        (at.cwd / name).unlink()
    for name in added:                      # a folder can be where a file was
        for parent in (at.cwd / name).parents:
            if parent == at.cwd or not reached(name):
                break
            with suppress(OSError):         # it is not empty, or it is not there
                parent.rmdir()
    missing = [name for name in changed if not os.path.lexists(at.cwd / name)]
    git._run(
        at, ["checkout-index", "-f", "-z", "--stdin"],
        input=b"".join(os.fsencode(name) + b"\0" for name in missing), env_extra=files, conf=_WHOLE,
    )


def land(
    git: GitWorkspace, at: _Ctx, old: str, new: str, both: Sequence[str], owner: str, still: Callable[[], bool],
    resolved: Resolved | None = None,
) -> str:
    """Move HEAD of this checkout from `old` to `new` with the uncommitted changes on top, still uncommitted.
    Returns the ref that keeps them as they were. `still`: looked at once nobody else can use the index.

    First the index, then the files, last the branch. Killed in between, the branch has not moved and what is
    there is part of both sides, so the next try ends it (docs/STATUS.md has the exception). In another order git
    would not know the new files."""
    assert at.git_dir is not None
    real, lock = at.git_dir / "index", at.git_dir / "index.lock"
    os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o666))
    try:
        if not still():
            raise WorkspaceError("The checkout changed meanwhile.")
        with _join(git, at, old, new, both, resolved, preview=False) as joined:
            ref = _save(git, at, owner, joined.commit)
            files = {"GIT_INDEX_FILE": str(joined.folder / "files")}
            staged = {"GIT_INDEX_FILE": str(joined.folder / "index")}
            _copy_index(real, joined.folder / "index")
            was, mode = real.read_bytes(), real.stat().st_mode & 0o777
            git._run(at, ["read-tree", "-i", "-m", joined.staged, joined.staged_after], env_extra=staged, conf=_WHOLE)
            _write(real, (joined.folder / "index").read_bytes(), mode)
            undo: Callable[[], object] = lambda: _put_back(git, at, joined)
            try:
                # Refuses, before it writes anything, if a file is not what was read above.
                git._run(at, ["read-tree", "-u", "-m", joined.before, joined.after], env_extra=files, conf=_WHOLE)
                undo = lambda: git._run(  # noqa: E731
                    at, ["read-tree", "-u", "-m", joined.after, joined.before], env_extra=files, conf=_WHOLE,
                )
                # So that git does not read every file again. It answers 1 when something is uncommitted.
                git._run(at, ["update-index", "-q", "--refresh"], env_extra=staged, conf=_WHOLE, check=False)
                _write(real, (joined.folder / "index").read_bytes(), mode)
                if git._run(
                    at, ["update-ref", "-m", f"merge {new}: Fast-forward", "HEAD", new, old], check=False,
                ).exit_code != 0:
                    raise WorkspaceError("The branch moved meanwhile.")
            except (WorkspaceError, OSError) as exc:
                try:
                    try:
                        undo()
                    finally:
                        _write(real, was, mode)
                except (WorkspaceError, OSError) as worse:
                    raise Half(f"{exc} {worse}", ref) from exc
                raise
            return ref
    finally:
        lock.unlink(missing_ok=True)
