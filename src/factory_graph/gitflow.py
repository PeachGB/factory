"""Git worktrees for tickets: every call is argv-only, hostile-worktree safe and idempotent."""
from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import re
import resource
import shlex
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path

from . import proc
from .contracts import (
    MERGE_FILES_MAX,
    DiffResult,
    IntegrationResult,
    MergeResult,
    WorkspaceError,
    WorkspaceInfo,
    WorktreeRepairable,
)

# Every hook event in githooks(5) plus post-index-change.  core.hooksPath only
# disables hook files; config-defined hooks (hook.<name>.event/.command) ignore it,
# so disable every event explicitly and add hook.<name>.enabled=false per call too.
_HOOK_EVENTS = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-receive",
    "update",
    "proc-receive",
    "post-receive",
    "post-update",
    "reference-transaction",
    "push-to-checkout",
    "pre-auto-gc",
    "post-rewrite",
    "sendemail-validate",
    "fsmonitor-watchman",
    "p4-changelist",
    "p4-prepare-changelist",
    "p4-post-changelist",
    "p4-pre-submit",
    "post-index-change",
)

# Applied before every git command. They stop config from running a program from the
# worktree (hooks, fsmonitor, filters/merge drivers are added per call below), stop
# signing/editors, and never make a network connection.
_GLOBAL_FLAGS = (
    "core.hooksPath=/dev/null",
    *(f"hook.{event}.enabled=false" for event in _HOOK_EVENTS),
    "core.fsmonitor=false",
    # Git's own values: with -1 in the repository's config it would wait for a lock for ever.
    "core.packedRefsTimeout=1000",
    "core.filesRefLockTimeout=100",
    "safe.bareRepository=explicit",
    "submodule.recurse=false",
    "protocol.allow=never",
    "commit.gpgSign=false",
    "gpg.program=false",
    "gpg.x509.program=false",
    "gpg.ssh.program=false",
    "merge.verifySignatures=false",
    # Not "text": the config can define a driver with that name. It cannot define one with a line break in it, and
    # for an unknown driver git uses its own text merge.
    "merge.default=none\nnone",
    "core.editor=false",
    "sequence.editor=false",
    "core.pager=cat",
    "merge.union.driver=false",
    "rerere.enabled=false",
    "rerere.autoUpdate=false",
    "gc.auto=0",
    "maintenance.auto=false",
)
_SHARED = re.compile(r"umask|group|all|world|everybody|true|false|[012]|0[67][0-7]{2}")      # git-config(1)
_MARKER_LINES = (b"<<<<<<< ", b">>>>>>> ")
_HEX_OBJECT = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_HEX_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_GIT_TIMEOUT_S = 120.0
_DYING_GIT_S = 10.0                 # for the git of a killed worker to end
_STALE_LOCK_S = 1.0                 # a lock is a leftover if it is the same file after this
_LIST_CAP = 64 * 1024 * 1024
_MAX_WALK_DEPTH = 1000
_READ_BLOCK = 64 * 1024
_QUARANTINE_ENTRY = "entry"


@dataclass(frozen=True)
class _Ctx:
    cwd: Path
    git_dir: Path
    work_tree: Path | None = None


@dataclass(frozen=True)
class _Record:
    path: Path
    branch: str
    git_dir: Path
    common_dir: Path
    repo: Path
    git_file: bytes
    base_sha: str
    checkout_pending: bool = False
    landing_base: str = ""          # the integration tip this ticket was about to land on

    def to_json(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "branch": self.branch,
            "git_dir": str(self.git_dir),
            "common_dir": str(self.common_dir),
            "repo": str(self.repo),
            "git_file": base64.b64encode(self.git_file).decode("ascii"),
            "base_sha": self.base_sha,
            "checkout_pending": self.checkout_pending,
            "landing_base": self.landing_base,
        }

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "_Record":
        return cls(
            path=Path(str(data["path"])),
            branch=str(data["branch"]),
            git_dir=Path(str(data["git_dir"])),
            common_dir=Path(str(data["common_dir"])),
            repo=Path(str(data["repo"])),
            git_file=base64.b64decode(str(data["git_file"])),
            base_sha=str(data["base_sha"]),
            checkout_pending=bool(data.get("checkout_pending", False)),
            landing_base=str(data.get("landing_base") or ""),
        )


@dataclass
class _QuarantineState:
    rec: _Record
    moved: list[str]
    failed: list[str]
    call_fd: int | None = None
    call_number: int | None = None
    entries: int = 0
    unavailable: str | None = None


def _walk_depth_limit() -> int:
    """Keep the descriptor stack well below the process soft descriptor limit."""
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return _MAX_WALK_DEPTH
    if soft == resource.RLIM_INFINITY or soft <= 0:
        return _MAX_WALK_DEPTH
    return max(16, min(_MAX_WALK_DEPTH, soft // 2))


@dataclass
class _WalkFrame:
    fd: int
    rel: tuple[str, ...]
    original_mode: int | None
    entries: list[tuple[str, bool]]
    targets: set[str]
    index: int = 0


def _open_directory(parent_fd: int, name: str) -> tuple[int, int | None]:
    """Open a child directory without following links, making it accessible if needed."""
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd,
        )
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid == os.geteuid() and mode & 0o700 != 0o700:
            os.fchmod(fd, mode | 0o700)
            return fd, mode
        return fd, None
    except PermissionError:
        # Pin the directory with O_PATH (no read permission needed, never follows a
        # symlink) and change its mode through /proc/self/fd, which acts on that inode.
        op = os.open(
            name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd,
        )
        try:
            st = os.fstat(op)
            mode = stat.S_IMODE(st.st_mode)
            if st.st_uid != os.geteuid():
                raise
            os.chmod(f"/proc/self/fd/{op}", mode | 0o700)
        finally:
            os.close(op)
        fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd,
        )
        return fd, mode if mode & 0o700 != 0o700 else None


def _env() -> dict[str, str]:
    home = os.environ.get("HOME") or os.path.expanduser("~")
    raw_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return {
        "PATH": proc.host_path(raw_path),
        "HOME": home,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
    }


def _decode(data: bytes) -> str:
    return os.fsdecode(data)


def _line(data: bytes) -> str:
    if data.endswith(b"\n"):
        data = data[:-1]
    return os.fsdecode(data)


def _short_error(res: proc.ProcResult) -> str:
    raw = (res.stderr + res.stdout).decode("utf-8", "replace")
    lines: list[str] = []
    for raw_line in raw.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        low = line.lower()
        if low.startswith("hint:"):
            continue
        if low.startswith("fatal:") or low.startswith("error:"):
            line = line.split(":", 1)[1].strip()
        if line:
            lines.append(line)
    text = "; ".join(lines) if lines else "unknown git error"
    if len(text) > 500:
        text = text[:500].rstrip() + " [truncated]"
    return text.rstrip(".")


def _read_driver_overrides(
    prefix: list[str], cwd: Path, timeout_s: float,
) -> list[tuple[str, str]]:
    """Settings that turn off every filter, merge and hook program named by git config, and the options
    that a branch adds to every merge into it."""
    argv = [
        *prefix, "config", "--includes", "--name-only", "-z",
        "--get-regexp", r"^(filter|merge|hook)\.|^branch\..*\.mergeoptions$",
    ]
    res = proc.run(
        argv, env=_env(), cwd=cwd, timeout_s=timeout_s, max_output=_LIST_CAP,
    )
    if res.timed_out:
        raise WorkspaceError("Reading git configuration timed out.")
    if res.truncated:
        raise WorkspaceError("Reading git configuration returned truncated output.")
    if res.exit_code == 1 and not res.stdout:
        return []
    if res.exit_code != 0:
        raise WorkspaceError(f"Could not read git configuration: {_short_error(res)}.")
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    # Only NUL ends a name: it can hold a carriage return, and half a name turns nothing off.
    for raw in res.stdout.split(b"\0"):
        entry = _decode(raw)
        if not entry:
            continue
        lower = entry.lower()
        parts = entry.split(".")
        if len(parts) < 3:
            continue
        if lower.startswith("filter."):
            name = ".".join(parts[1:-1])
            values = (
                (f"filter.{name}.clean", ""),
                (f"filter.{name}.smudge", ""),
                (f"filter.{name}.process", ""),
                (f"filter.{name}.required", "false"),
            )
        elif lower.startswith("merge."):
            name = ".".join(parts[1:-1])
            values = ((f"merge.{name}.driver", "false"),)
        elif lower.startswith("hook."):
            name = ".".join(parts[1:-1])
            if not name:
                continue
            values = ((f"hook.{name}.enabled", "false"),)
        elif lower.startswith("branch."):
            values = ((entry, ""),)
        else:
            continue
        for pair in values:
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
    return out


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns


def _read_regular(path: Path, limit: int = 64 * 1024) -> bytes:
    """A small file that whoever made the repository can have chosen. Always ends, or fails with OSError: a FIFO in
    its place would block an ordinary open for ever."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        with os.fdopen(fd, "rb", closefd=False) as file:
            content = file.read(limit + 1)
    finally:
        os.close(fd)
    if len(content) > limit:
        raise OSError(errno.EFBIG, "file too large", str(path))
    return content


class _Markers:
    """Reads a file in pieces and says if it has conflict markers."""

    def __init__(self) -> None:
        self._found, self._start = False, b""

    def feed(self, data: bytes) -> None:
        first, *rest = data.split(b"\n")
        self._start += first[:8 - len(self._start)]
        if rest:
            self._found = self.value() or any(line.startswith(_MARKER_LINES) for line in rest[:-1])
            self._start = rest[-1][:8]

    def value(self) -> bool:
        return self._found or self._start.startswith(_MARKER_LINES)


class _Lines:
    """Reads a file in pieces and gives its digest, and the one it has when git turns each CRLF into LF. Content with
    a NUL is not text, whatever the attributes say: there a CRLF is data, and both digests are the same."""

    def __init__(self) -> None:
        self._same, self._turned, self._kept = hashlib.sha256(), hashlib.sha256(), b""
        self._binary = False

    def feed(self, data: bytes) -> None:
        self._same.update(data)
        self._binary = self._binary or b"\0" in data
        data = self._kept + data
        self._kept = b"\r" if data.endswith(b"\r") else b""      # its LF can be in the next piece
        self._turned.update(data.removesuffix(self._kept).replace(b"\r\n", b"\n"))

    def value(self) -> tuple[bytes, bytes]:
        self._turned.update(self._kept)
        self._kept = b""
        return self._same.digest(), (self._same if self._binary else self._turned).digest()


class _Blobs:
    """Reads the output of `git cat-file --batch` in pieces and gives each blob to its own reader."""

    def __init__(self, readers: Sequence[_Markers | _Lines]) -> None:
        self._readers, self._head, self._left = iter(readers), b"", 0
        self._reader: _Markers | _Lines | None = None
        self._lost = False              # git does not have one: what follows is not read
        self.pending = len(readers)

    def feed(self, data: bytes) -> None:
        while data and not self._lost:
            if self._reader is None:
                line, end, data = data.partition(b"\n")
                self._head += line
                if end and self._head.endswith(b" missing"):
                    self._lost = True
                elif end and self._head.count(b" ") == 2:
                    self._left, self._reader = int(self._head.rsplit(b" ", 1)[1]), next(self._readers)
                    self._head = b""
                continue
            piece = data[:self._left]
            if piece:
                self._reader.feed(piece)
                self._left -= len(piece)
                data = data[len(piece):]
            elif data:                  # the line break after the content
                self._reader, self.pending, data = None, self.pending - 1, data[1:]


def _subcommand(args: Sequence[bytes]) -> bytes:
    """`commit` in `git -C folder -c key=value commit -m text`."""
    rest = iter(args[1:])
    for arg in rest:
        if arg in (b"-C", b"-c", b"--git-dir", b"--work-tree", b"--namespace", b"--config-env", b"--attr-source"):
            next(rest, None)
        elif not arg.startswith(b"-"):
            return arg
    return b""


def _running_git(repo: Path | None, common: Path, admin: Path | None, wt: Path) -> int | None:
    """The pid of a living git that can hold a lock of this ticket. The factory's name in their arguments the folder
    of the ticket, or the repository and the ticket's branch or result, also while the launcher of proc.run has not
    become git yet. With `repo`, also any git that the user has working in it."""
    places = [os.fsencode(path) for path in (admin, wt) if path is not None]
    ticket, git_dir = os.fsencode(wt.name), os.fsencode(common)
    near = [os.fsencode(path) for path in (wt, *((repo, common) if repo is not None else ()))]
    for link in (common / "worktrees").glob("*/gitdir") if repo is not None else ():
        try:
            near.append(os.path.dirname(os.path.join(os.fsencode(link.parent), _read_regular(link).rstrip(b"\n"))))
        except OSError:
            continue
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        proc_dir = Path("/proc") / entry
        try:
            args = (proc_dir / "cmdline").read_bytes().split(b"\0")
            name = (proc_dir / "comm").read_bytes()
            if b"core.hooksPath=/dev/null" in args:
                if any(place in arg for place in places for arg in args) or (
                    b"--git-dir=" + git_dir in args and any(ticket in arg for arg in args)
                ):
                    return int(entry)
            elif name.startswith(b"git") and _subcommand(args) != b"fsmonitor--daemon":     # it takes no locks
                # A child of another git has the folder in GIT_DIR; one that the user started is in the worktree.
                env = (proc_dir / "environ").read_bytes().split(b"\0")
                if any(value.removeprefix(b"GIT_DIR=") in places for value in env if value.startswith(b"GIT_DIR=")):
                    return int(entry)
                cwd = os.fsencode(os.readlink(proc_dir / "cwd"))
                if any(cwd == place or cwd.startswith(place + b"/") for place in near) or (
                    repo is not None and any(text.rpartition(b"=")[2] == git_dir for text in (*args, *env))
                ):
                    return int(entry)
        except OSError:
            continue                    # it ended meanwhile, or it is not of this user
    return None


def _add_error_names_path(res: proc.ProcResult) -> bool:
    raw = (res.stderr + res.stdout).decode("utf-8", "replace")
    # Environment failures are not repairable by build, even when git names the
    # path it was indexing; check the text with quoted paths removed.
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", raw).lower()
    if any(marker in unquoted for marker in (
        "no space left on device", "quota exceeded", "read-only file system",
        "insufficient permission", "failed to insert into database",
        "unable to create temporary file",
    )):
        return False
    if any(marker in raw for marker in (
        "invalid path '", "unable to add '", "unable to index file '",
        'open("', "could not open directory '",
    )):
        return True
    return bool(re.search(r"error:[^\n]*'[^'\n]+'", raw))


def _many(names: Sequence[str]) -> str:
    more = f" and {len(names) - MERGE_FILES_MAX} more ({len(names)} in total)" if len(names) > MERGE_FILES_MAX else ""
    return ", ".join(map(_quote_relpath, names[:MERGE_FILES_MAX])) + more


def _some(names: Sequence[str]) -> str:
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(map(_quote_relpath, names[:3])) + more


def _quote_relpath(value: str) -> str:
    return json.dumps(value.replace(os.sep, "/"))


def _quote_path(root: Path, path: Path) -> str:
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        relative = os.fspath(path)
    return _quote_relpath(relative)


def _scoped(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        top = self._scope_depth == 0
        if top:
            self._driver_cache.clear()
        self._scope_depth += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._scope_depth -= 1
    return wrapper


def _remove_tree(path: Path) -> list[str]:
    """Remove a tree by descriptors, restoring owner access first. Returns failure messages."""
    errors: list[str] = []
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return errors
    except OSError as exc:
        return [f"could not inspect {json.dumps(str(path))}: {exc.strerror or exc}"]
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        try:
            os.unlink(path)
        except OSError as exc:
            errors.append(f"could not remove {json.dumps(str(path))}: {exc.strerror or exc}")
        return errors
    if st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) & 0o700 != 0o700:
        try:
            os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
        except OSError as exc:
            return [f"could not restore access to {json.dumps(str(path))}: {exc.strerror or exc}"]
    try:
        root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return errors
    except OSError as exc:
        return [f"could not open {json.dumps(str(path))}: {exc.strerror or exc}"]
    fd: int | None = root_fd
    try:
        try:
            root_names = [entry.name for entry in os.scandir(root_fd)]
            root_stat = os.fstat(root_fd)
        except OSError as exc:
            errors.append(f"could not list {json.dumps(str(path))}: {exc.strerror or exc}")
            return errors
        root_id = (root_stat.st_dev, root_stat.st_ino)
        # Only the current directory descriptor is open; parents are reopened with ".." on
        # unwind, so very deep trees do not exhaust the descriptor limit. Each frame
        # remembers the identity of itself and its parent, so a moved folder is not
        # removed from wherever ".." points now.
        stack: list[list[object]] = [["", root_names, 0, None, root_id]]
        while stack:
            frame = stack[-1]
            names = frame[1]
            index = frame[2]
            assert isinstance(names, list) and isinstance(index, int)
            if index < len(names):
                frame[2] = index + 1
                name = names[index]
                assert fd is not None
                try:
                    child_st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError as exc:
                    errors.append(f"could not inspect exported entry: {exc.strerror or exc}")
                    continue
                if stat.S_ISDIR(child_st.st_mode):
                    if (
                        child_st.st_uid == os.geteuid()
                        and stat.S_IMODE(child_st.st_mode) & 0o700 != 0o700
                    ):
                        try:
                            os.chmod(
                                name,
                                stat.S_IMODE(child_st.st_mode) | 0o700,
                                dir_fd=fd,
                            )
                        except OSError as exc:
                            errors.append(
                                f"could not restore access to exported folder: {exc.strerror or exc}"
                            )
                            continue
                    try:
                        child_fd = os.open(
                            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd,
                        )
                    except OSError as exc:
                        errors.append(f"could not open exported folder: {exc.strerror or exc}")
                        continue
                    try:
                        child_names = [entry.name for entry in os.scandir(child_fd)]
                        child_stat = os.fstat(child_fd)
                        parent_stat = os.fstat(fd)
                    except OSError as exc:
                        errors.append(f"could not list exported folder: {exc.strerror or exc}")
                        os.close(child_fd)
                        continue
                    os.close(fd)
                    fd = child_fd
                    stack.append([
                        name, child_names, 0,
                        (parent_stat.st_dev, parent_stat.st_ino),
                        (child_stat.st_dev, child_stat.st_ino),
                    ])
                else:
                    try:
                        os.unlink(name, dir_fd=fd)
                    except OSError as exc:
                        errors.append(f"could not remove exported file: {exc.strerror or exc}")
                continue
            stack.pop()
            entry_name = frame[0]
            assert fd is not None
            if not stack:
                os.close(fd)
                fd = None
                try:
                    current = os.lstat(path)
                except OSError as exc:
                    errors.append(f"could not remove exported folder: {exc.strerror or exc}")
                    break
                if (current.st_dev, current.st_ino) != root_id:
                    errors.append("could not remove exported folder: it was moved or replaced")
                    break
                try:
                    os.rmdir(path)
                except OSError as exc:
                    errors.append(f"could not remove exported folder: {exc.strerror or exc}")
                break
            try:
                parent_fd = os.open(
                    "..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd,
                )
            except OSError as exc:
                errors.append(f"could not open exported folder: {exc.strerror or exc}")
                os.close(fd)
                fd = None
                break
            try:
                parent_stat = os.fstat(parent_fd)
            except OSError as exc:
                errors.append(f"could not inspect exported folder: {exc.strerror or exc}")
                os.close(parent_fd)
                os.close(fd)
                fd = None
                break
            expected_parent = frame[3]
            if (parent_stat.st_dev, parent_stat.st_ino) != expected_parent:
                errors.append(
                    "could not remove exported folder: its parent moved during removal"
                )
                os.close(parent_fd)
                os.close(fd)
                fd = None
                break
            try:
                current = os.stat(entry_name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                errors.append(f"could not remove exported folder: {exc.strerror or exc}")
                os.close(parent_fd)
                os.close(fd)
                fd = None
                break
            if (current.st_dev, current.st_ino) != frame[4]:
                errors.append(
                    "could not remove exported folder: it was replaced during removal"
                )
                os.close(parent_fd)
                os.close(fd)
                fd = None
                break
            os.close(fd)
            fd = parent_fd
            try:
                os.rmdir(entry_name, dir_fd=parent_fd)
            except OSError as exc:
                errors.append(f"could not remove exported folder: {exc.strerror or exc}")
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return errors


def _same_file(fd: int, path: Path) -> bool:
    try:
        current = os.stat(path)
        opened = os.fstat(fd)
    except OSError:
        return False
    return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def _acquire_export_lock(lock_path: Path, *, blocking: bool) -> int | None:
    """Lock the current lock file; an unlinked file is retried with a fresh name."""
    while True:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                fcntl.flock(fd, flags)
            except OSError:
                if blocking:
                    raise
                os.close(fd)
                return None
            if _same_file(fd, lock_path):
                return fd
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.close(fd)


class GitWorkspace:
    """Workspace implemented with git worktrees under ``state_dir/worktrees``."""

    def __init__(
        self, state_dir: Path | str, integration_branch: str = "dev", *,
        timeout_s: float = _GIT_TIMEOUT_S,
    ) -> None:
        self._state_dir = Path(state_dir).resolve()
        self._integration_branch = integration_branch
        self._timeout_s = timeout_s
        self._deadline: float | None = None
        self._worktrees_dir = self._state_dir / "worktrees"
        self._meta_dir = self._state_dir / "gitflow"
        self._tmp_dir = self._meta_dir / "tmp"
        self._exports_dir = self._state_dir / "exports"
        self._records: dict[Path, _Record] = {}
        self._empty_trees: dict[Path, str] = {}
        self._driver_cache: dict[tuple, list[tuple[str, str]]] = {}
        self._scope_depth = 0
        for directory in (
            self._state_dir, self._worktrees_dir, self._meta_dir, self._tmp_dir,
            self._exports_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._git: str | None = None
        self.cleanup_exports()

    # --- low-level git ---------------------------------------------------

    @contextmanager
    def _within(self, seconds: float) -> Iterator[None]:
        """Every git call of the block shares this time. Past it they fail with a WorkspaceError."""
        outer, mine = self._deadline, time.monotonic() + seconds
        self._deadline = mine if outer is None else min(outer, mine)
        try:
            yield
        finally:
            self._deadline = outer

    def _expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def _time_left(self) -> float:
        if self._deadline is None:
            return self._timeout_s
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise WorkspaceError("Git took too long.")
        return min(self._timeout_s, left)

    def _git_bin(self) -> str:
        if self._git is None:
            raw_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
            git = shutil.which("git", path=proc.host_path(raw_path))
            if not git:
                raise WorkspaceError("git is not available on an absolute PATH entry.")
            self._git = os.path.abspath(git)
        return self._git

    def _prefix(self, ctx: _Ctx, extra_global: tuple[str, ...] = ()) -> list[str]:
        argv = [self._git_bin(), "--no-pager"]
        if ctx.git_dir is not None:
            argv.append(f"--git-dir={ctx.git_dir}")
            if ctx.work_tree is not None:
                argv.append(f"--work-tree={ctx.work_tree}")
        argv.extend(extra_global)
        for conf in _GLOBAL_FLAGS:
            argv.extend(["-c", conf])
        return argv

    def _driver_overrides(
        self, ctx: _Ctx, extra_global: tuple[str, ...] = (),
    ) -> list[tuple[str, str]]:
        cache_key = (ctx.git_dir, ctx.work_tree)
        if self._scope_depth > 0 and cache_key in self._driver_cache:
            return self._driver_cache[cache_key]
        out = _read_driver_overrides(
            self._prefix(ctx, extra_global), ctx.cwd, self._time_left(),
        )
        if self._scope_depth > 0:
            self._driver_cache[cache_key] = out
        return out

    def _run(
        self, ctx: _Ctx, args: list[str], *, env_extra: dict[str, str] | None = None,
        conf: tuple[str, ...] = (), extra_global: tuple[str, ...] = (),
        input: bytes | None = None, ok: tuple[int, ...] = (0,), check: bool = True,
        max_output: int = 2_000_000, allow_truncated: bool = False,
        on_stdout: Callable[[bytes], None] | None = None,
    ) -> proc.ProcResult:
        env = _env()
        if env_extra:
            env.update(env_extra)
        argv = self._prefix(ctx, extra_global)
        for item in conf:
            argv.extend(["-c", item])
        overrides = self._driver_overrides(ctx, extra_global)
        if overrides:
            env["GIT_CONFIG_COUNT"] = str(len(overrides))
            for index, (key, value) in enumerate(overrides):
                env[f"GIT_CONFIG_KEY_{index}"] = key
                env[f"GIT_CONFIG_VALUE_{index}"] = value
        argv.extend(args)
        res = proc.run(
            argv, env=env, cwd=ctx.cwd, timeout_s=self._time_left(),
            max_output=max_output, stdin=input, **({} if on_stdout is None else {"on_stdout": on_stdout}),
        )
        if res.timed_out:
            raise WorkspaceError(f"Git {args[0]} timed out.")
        if res.truncated and not allow_truncated:
            raise WorkspaceError(f"Git {args[0]} output was truncated.")
        if check and res.exit_code not in ok:
            raise WorkspaceError(f"Git {args[0]} failed: {_short_error(res)}.")
        return res

    def _one(self, ctx: _Ctx, args: list[str], **kwargs) -> str:
        res = self._run(ctx, args, **kwargs)
        return _line(res.stdout)

    def _rev(self, ctx: _Ctx, rev: str) -> str | None:
        res = self._run(
            ctx, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], check=False,
        )
        if res.exit_code != 0:
            return None
        return _line(res.stdout)

    def _tip(self, ctx: _Ctx, ref: str) -> str | None:
        """The commit of exactly this ref. For a missing one, rev-parse goes on to refs/tags/<ref> and others."""
        res = self._run(
            ctx, ["for-each-ref", "--count=1", "--format=%(refname)%00%(objecttype)%00%(objectname)", ref],
            check=False,
        )
        name, _, rest = _line(res.stdout).partition("\0")
        kind, _, sha = rest.partition("\0")
        return sha if res.exit_code == 0 and name == ref and kind == "commit" else None

    def _rev_tree(self, ctx: _Ctx, rev: str) -> str:
        return self._one(ctx, ["rev-parse", "--verify", f"{rev}^{{tree}}"])

    def _empty_tree(self, ctx: _Ctx) -> str:
        ctx_key = ctx.git_dir
        cached = self._empty_trees.get(ctx_key)
        if cached is not None:
            return cached
        sha = self._one(ctx, ["hash-object", "-t", "tree", "--stdin"], input=b"")
        self._empty_trees[ctx_key] = sha
        return sha

    def _is_ancestor(self, ctx: _Ctx, older: str, newer: str) -> bool:
        res = self._run(
            ctx, ["merge-base", "--is-ancestor", older, newer], check=False,
        )
        if res.exit_code == 0:
            return True
        if res.exit_code == 1:
            return False
        raise WorkspaceError(f"Could not find the common ancestor: {_short_error(res)}.")

    def _update_ref(
        self, ctx: _Ctx, ref: str, new_sha: str, old_sha: str, *, deref: bool = True,
    ) -> proc.ProcResult:
        """`deref=False` never moves another branch, even if `ref` became a symbolic ref meanwhile."""
        return self._run(
            ctx, ["update-ref", *(() if deref else ("--no-deref",)), ref, new_sha, old_sha], check=False,
        )

    # --- record and safety -----------------------------------------------

    def _key(self, path: Path) -> str:
        raw = os.fsencode(str(path))
        return hashlib.sha256(raw).hexdigest()

    def _meta_path(self, path: Path) -> Path:
        return self._meta_dir / f"{self._key(path)}.json"

    def _save_record(self, rec: _Record) -> None:
        self._records[rec.path] = rec
        target = self._meta_path(rec.path)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        data = json.dumps(rec.to_json()).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, target)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def _record(self, ws: WorkspaceInfo) -> _Record:
        path = Path(ws.path)
        rec = self._records.get(path)
        if rec is None:
            meta = self._meta_path(path)
            if meta.is_file():
                try:
                    data = json.loads(meta.read_text("utf-8"))
                    rec = _Record.from_json(data)
                except (ValueError, KeyError, OSError) as exc:
                    raise WorkspaceError(f"Could not read the workspace metadata: {exc}.") from exc
                self._records[path] = rec
        if rec is None:
            raise WorkspaceError("This workspace is not prepared in this state directory.")
        if rec.branch != ws.branch:
            raise WorkspaceError("The workspace branch does not match the prepared worktree.")
        return rec

    def _root_git_error(self, rec: _Record) -> str | None:
        wt = rec.path
        if not wt.is_dir():
            return f"The worktree is missing: {json.dumps(str(wt.name))}."
        git_file = wt / ".git"
        try:
            st = os.lstat(git_file)
        except OSError:
            return "The worktree root .git file is missing."
        if not stat.S_ISREG(st.st_mode):
            return "The worktree root .git is not a regular file."
        try:
            content = _read_regular(git_file)
        except OSError:
            return "The worktree root .git file is unreadable."
        if content != rec.git_file:
            return "The worktree root .git file was replaced."
        return None

    def _validate_root(self, ws: WorkspaceInfo) -> _Record:
        rec = self._record(ws)
        if Path(ws.path) != rec.path:
            raise WorkspaceError("The workspace path does not match the prepared worktree.")
        error = self._root_git_error(rec)
        if error is not None:
            raise WorkspaceError(error)
        return rec

    def _quarantine_root(self, rec: _Record) -> Path:
        return self._state_dir / "quarantine" / rec.path.name

    def _open_call_folder(self, state: _QuarantineState) -> bool:
        if state.call_fd is not None:
            return True
        base = self._quarantine_root(state.rec)
        try:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            largest = 0
            scan = os.scandir(base)
            try:
                for child in scan:
                    if child.name.isdigit() and child.is_dir(follow_symlinks=False):
                        largest = max(largest, int(child.name))
            finally:
                scan.close()
            base_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                number = largest + 1
                while True:
                    try:
                        os.mkdir(str(number), 0o700, dir_fd=base_fd)
                        break
                    except FileExistsError:
                        number += 1
                call_fd = os.open(
                    str(number), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=base_fd,
                )
            finally:
                os.close(base_fd)
        except OSError as exc:
            state.unavailable = exc.strerror or "cannot create quarantine directory"
            return False
        state.call_fd = call_fd
        state.call_number = number
        return True

    def _neutral_rename(
        self, state: _QuarantineState, src_fd: int, name: str,
        rel_parts: tuple[str, ...], quoted: str, prefix: str,
    ) -> bool:
        neutral = "quarantined-entry-" + uuid.uuid4().hex
        self._make_entry_movable(src_fd, name)
        try:
            os.rename(name, neutral, src_dir_fd=src_fd, dst_dir_fd=src_fd)
        except OSError as exc:
            state.failed.append(
                f"{prefix}; could not rename it in place either: "
                f"{exc.strerror or 'rename failed'}."
            )
            return False
        new_rel = "/".join((*rel_parts[:-1], neutral))
        state.moved.append(new_rel)
        state.failed.append(
            f"{prefix}; renamed it in place to {_quote_relpath(new_rel)}."
        )
        return True

    @staticmethod
    def _make_entry_movable(src_fd: int, name: str) -> None:
        try:
            st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        except OSError:
            return
        if not stat.S_ISDIR(st.st_mode):
            return
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid != os.geteuid() or mode & 0o700 == 0o700:
            return
        try:
            op = os.open(
                name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=src_fd,
            )
        except OSError:
            return
        try:
            os.chmod(f"/proc/self/fd/{op}", mode | 0o700)
        except OSError:
            pass
        finally:
            os.close(op)

    def _quarantine_move(
        self, state: _QuarantineState, src_fd: int, name: str,
        rel_parts: tuple[str, ...], *, is_git_entry: bool,
    ) -> bool:
        rel = "/".join(rel_parts)
        quoted = _quote_relpath(rel)
        if state.call_fd is None:
            if state.unavailable is not None or not self._open_call_folder(state):
                reason = state.unavailable or "cannot create quarantine directory"
                if is_git_entry:
                    return self._neutral_rename(
                        state, src_fd, name, rel_parts, quoted,
                        f"Could not quarantine nested .git entry {quoted}: {reason}",
                    )
                state.failed.append(
                    f"Could not quarantine nested .git entry {quoted}: {reason}."
                )
                return False
        call_fd = state.call_fd
        assert call_fd is not None
        state.entries += 1
        folder_name = str(state.entries)
        try:
            os.mkdir(folder_name, 0o700, dir_fd=call_fd)
            inner_fd = os.open(
                folder_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=call_fd,
            )
        except OSError as exc:
            reason = exc.strerror or "cannot create quarantine folder"
            if is_git_entry:
                return self._neutral_rename(
                    state, src_fd, name, rel_parts, quoted,
                    f"Could not quarantine nested .git entry {quoted}: {reason}",
                )
            state.failed.append(
                f"Could not quarantine nested .git entry {quoted}: {reason}."
            )
            return False
        log_error: str | None = None
        try:
            log_fd = os.open(
                "log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=inner_fd,
            )
        except OSError as exc:
            log_fd = -1
            log_error = exc.strerror or "write failed"
        if log_fd >= 0:
            try:
                os.write(
                    log_fd,
                    (json.dumps(rel) + "\n").encode("utf-8", "replace"),
                )
            except OSError as exc:
                log_error = exc.strerror or "write failed"
            finally:
                os.close(log_fd)
        if log_error is not None:
            state.failed.append(
                f"Could not record the quarantine log for nested .git entry {quoted}: "
                f"{log_error}."
            )
        self._make_entry_movable(src_fd, name)
        try:
            os.rename(
                name, _QUARANTINE_ENTRY, src_dir_fd=src_fd, dst_dir_fd=inner_fd,
            )
        except OSError as exc:
            move_error = exc.strerror or "move failed"
            try:
                os.unlink("log", dir_fd=inner_fd)
            except OSError:
                pass
            os.close(inner_fd)
            try:
                os.rmdir(folder_name, dir_fd=call_fd)
            except OSError:
                pass
            if is_git_entry:
                return self._neutral_rename(
                    state, src_fd, name, rel_parts, quoted,
                    f"Could not move nested .git entry {quoted} out of the worktree: "
                    f"{move_error}",
                )
            state.failed.append(
                f"Could not move nested .git entry {quoted} out of the worktree: "
                f"{move_error}."
            )
            return False
        try:
            os.fchmod(inner_fd, 0)
        except OSError as exc:
            state.failed.append(
                f"Could not lock the quarantine folder for nested .git entry {quoted}: "
                f"{exc.strerror or 'chmod failed'}."
            )
        finally:
            os.close(inner_fd)
        state.moved.append(rel)
        return True

    @staticmethod
    def _close_frame(frame: _WalkFrame) -> None:
        try:
            if frame.original_mode is not None:
                os.fchmod(frame.fd, frame.original_mode)
        except OSError:
            pass
        try:
            os.close(frame.fd)
        except OSError:
            pass

    def _make_frame(
        self, state: _QuarantineState, fd: int, rel: tuple[str, ...],
        original_mode: int | None, *, is_root: bool,
        keep_root_git: bool = True,
    ) -> _WalkFrame | None:
        try:
            scan = os.scandir(fd)
            entries: list[tuple[str, bool]] = []
            try:
                for entry in scan:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError as exc:
                        state.failed.append(
                            f"Could not inspect worktree entry "
                            f"{_quote_relpath('/'.join((*rel, entry.name)))}: "
                            f"{exc.strerror or 'inspect failed'}."
                        )
                        is_dir = False
                    entries.append((entry.name, is_dir))
            finally:
                scan.close()
        except OSError as exc:
            shown = _quote_relpath("/".join(rel)) if rel else '"."'
            state.failed.append(
                f"Could not inspect worktree directory {shown}: "
                f"{exc.strerror or 'inspect failed'}."
            )
            return None
        entries.sort(key=lambda item: os.fsencode(item[0]))
        names = {name for name, _dir in entries}
        targets: set[str] = set()
        for name, _is_dir in entries:
            if is_root and keep_root_git and name == ".git":
                continue
            if name.lower() == ".git":
                targets.add(name)
        try:
            literal = os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except OSError:
            literal = None
        if literal is not None:
            literal_ino = (literal.st_dev, literal.st_ino)
            if is_root and keep_root_git:
                filtered: set[str] = set()
                for name in targets:
                    try:
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if (st.st_dev, st.st_ino) != literal_ino:
                        filtered.add(name)
                targets = filtered
            elif ".git" in names:
                targets.add(".git")
            else:
                found = False
                for name, _is_dir in entries:
                    try:
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if (st.st_dev, st.st_ino) == literal_ino:
                        targets.add(name)
                        found = True
                        break
                if not found:
                    targets.add(".git")
                    entries.append((".git", False))
        return _WalkFrame(
            fd=fd, rel=rel, original_mode=original_mode,
            entries=entries, targets=targets,
        )

    def _secure_record(
        self, rec: _Record, *, protect_root_git: bool = True,
    ) -> tuple[str, ...]:
        """Move every nested .git out. One that resists does not stop the others; it raises at the end."""
        root = rec.path
        state = _QuarantineState(rec=rec, moved=[], failed=[])
        frames: list[_WalkFrame] = []
        depth_limit = _walk_depth_limit()
        try:
            try:
                parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
            except OSError as exc:
                raise WorktreeRepairable(
                    f"Could not inspect worktree directory \".\": {exc.strerror or 'inspect failed'}."
                ) from exc
            try:
                root_fd, root_mode = _open_directory(parent_fd, root.name)
            except OSError as exc:
                raise WorktreeRepairable(
                    f"Could not inspect worktree directory \".\": {exc.strerror or 'inspect failed'}."
                ) from exc
            finally:
                os.close(parent_fd)
            root_frame = self._make_frame(
                state, root_fd, (), root_mode, is_root=True,
                keep_root_git=protect_root_git,
            )
            if root_frame is None:
                self._close_frame(_WalkFrame(root_fd, (), root_mode, [], set()))
            else:
                frames.append(root_frame)
            while frames:
                frame = frames[-1]
                if frame.index >= len(frame.entries):
                    frames.pop()
                    self._close_frame(frame)
                    continue
                name, is_dir = frame.entries[frame.index]
                frame.index += 1
                rel_parts = (*frame.rel, name)
                if name in frame.targets:
                    self._quarantine_move(
                        state, frame.fd, name, rel_parts, is_git_entry=True,
                    )
                    continue
                if not is_dir:
                    continue
                child_depth = len(frame.rel) + 1
                if child_depth >= depth_limit:
                    if self._quarantine_move(
                        state, frame.fd, name, rel_parts, is_git_entry=False,
                    ):
                        state.failed.append(
                            f"Worktree path {_quote_relpath('/'.join(rel_parts))} "
                            f"is deeper than {depth_limit} directories; moved the "
                            "whole subtree to quarantine for inspection."
                        )
                    continue
                try:
                    child_fd, child_mode = _open_directory(frame.fd, name)
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        state.failed.append(
                            f"Could not inspect worktree directory "
                            f"{_quote_relpath('/'.join(rel_parts))}: "
                            f"{exc.strerror or 'inspect failed'}."
                        )
                    continue
                child_frame = self._make_frame(
                    state, child_fd, rel_parts, child_mode, is_root=False,
                )
                if child_frame is None:
                    self._close_frame(_WalkFrame(child_fd, rel_parts, child_mode, [], set()))
                else:
                    frames.append(child_frame)
        finally:
            while frames:
                self._close_frame(frames.pop())
            if state.call_fd is not None:
                try:
                    os.close(state.call_fd)
                except OSError:
                    pass
        if state.failed:
            more = f" (and {len(state.failed) - 3} more)" if len(state.failed) > 3 else ""
            raise WorktreeRepairable(" ".join(state.failed[:3]) + more)
        return tuple(state.moved)

    @_scoped
    def secure(self, ws: WorkspaceInfo) -> tuple[str, ...]:
        rec = self._validate_root(ws)
        return self._secure_record(rec)

    @_scoped
    def secure_directory(self, path: Path) -> tuple[str, ...]:
        """Move every .git entry out of a plain folder, including one at its root (try copies)."""
        path = Path(path)
        if not path.is_dir() or path.is_symlink():
            return ()
        rec = _Record(
            path=path, branch="", git_dir=path, common_dir=path, repo=path,
            git_file=b"", base_sha="",
        )
        return self._secure_record(rec, protect_root_git=False)

    def _ticket_record(self, ticket_id: str) -> _Record | None:
        """What prepare() wrote down about a ticket's worktree, by any process."""
        if not ticket_id or "/" in ticket_id or ticket_id in (".", "..") or "\0" in ticket_id:
            raise WorkspaceError("Invalid ticket id for a worktree.")
        wt = self._worktrees_dir / ticket_id
        rec = self._records.get(wt)
        if rec is None:
            meta = self._meta_path(wt)
            if not meta.is_file():
                return None
            try:
                rec = _Record.from_json(json.loads(meta.read_text("utf-8")))
            except (ValueError, KeyError, OSError) as exc:
                raise WorkspaceError(f"Could not read the workspace metadata: {exc}.") from exc
            self._records[wt] = rec
        return rec

    def prepared(self, ticket_id: str) -> WorkspaceInfo | None:
        """The worktree of a ticket, for a process that did not prepare it. None when it has none."""
        rec = self._ticket_record(ticket_id)
        if rec is None or not rec.path.is_dir() or rec.path.is_symlink():
            return None
        return WorkspaceInfo(path=rec.path, branch=rec.branch, base_sha=rec.base_sha)

    @_scoped
    def secure_ticket(self, ticket_id: str) -> tuple[str, ...]:
        rec = self._ticket_record(ticket_id)
        if rec is None:
            return ()
        if not os.path.lexists(rec.path):
            return ()
        if rec.path.is_symlink() or not rec.path.is_dir():
            raise WorkspaceError(
                f"The worktree path exists but is not a directory: {rec.path}."
            )
        root_error = self._root_git_error(rec)
        try:
            moved = self._secure_record(rec)
        except WorktreeRepairable as exc:
            if root_error is None:
                raise
            raise WorkspaceError(f"{root_error} {exc}") from exc
        if root_error is not None:
            raise WorkspaceError(root_error)
        return moved

    def _assert_safe(self, ws: WorkspaceInfo) -> _Record:
        rec = self._validate_root(ws)
        self._secure_record(rec)
        return rec

    # --- worktree discovery helpers --------------------------------------

    def _parse_worktrees(self, ctx: _Ctx) -> list[dict[str, str]]:
        res = self._run(ctx, ["worktree", "list", "--porcelain", "-z"], max_output=_LIST_CAP)
        records: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for token in res.stdout.split(b"\0"):
            if token == b"":
                if current:
                    records.append(current)
                    current = {}
                continue
            key, _, value = token.partition(b" ")
            current[_decode(key)] = _decode(value)
        if current:
            records.append(current)
        return records

    def _find_worktree(
        self, ctx: _Ctx, path: Path,
    ) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
        target = os.path.normpath(str(path))
        entries = self._parse_worktrees(ctx)
        for entry in entries:
            if os.path.normpath(entry.get("worktree", "")) == target:
                return entry, entries
        return None, entries

    def _unmerged(self, ctx: _Ctx) -> list[str]:
        res = self._run(ctx, ["ls-files", "-u", "-z"], max_output=_LIST_CAP)
        paths: list[str] = []
        seen: set[str] = set()
        for entry in res.stdout.split(b"\0"):
            if not entry:
                continue
            _, sep, raw_path = entry.partition(b"\t")
            if not sep:
                continue
            path = _decode(raw_path)
            if path not in seen:
                seen.add(path)
                paths.append(path)
        return paths

    def _tracked_paths(self, ctx: _Ctx) -> set[str]:
        res = self._run(ctx, ["ls-files", "-z"], max_output=_LIST_CAP)
        return {_decode(entry) for entry in res.stdout.split(b"\0") if entry}

    @staticmethod
    def _open_inside(worktree: Path, rel: str) -> int | None:
        """A regular file of the worktree, through no symbolic link. None when there is no such file."""
        parts = rel.split("/")
        if not parts or any(part in ("", ".", "..") for part in parts):
            return None

        def failed(exc: OSError) -> WorkspaceError:
            error = WorktreeRepairable if exc.errno in (errno.EACCES, errno.EPERM) else WorkspaceError
            return error(f"Could not read conflicted file {_quote_relpath(rel)}: {exc.strerror or 'read failed'}.")
        try:
            fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return None
        for index, part in enumerate(parts, 1):
            kind = os.O_NONBLOCK if index == len(parts) else os.O_DIRECTORY
            try:
                child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | kind, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                    return None
                raise failed(exc) from exc
            finally:
                os.close(fd)
            fd = child
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return fd

    def _has_markers(self, worktree: Path, rel: str) -> bool:
        fd = self._open_inside(worktree, rel)
        if fd is None:
            return False
        try:
            found = _Markers()
            while chunk := os.read(fd, _READ_BLOCK):
                found.feed(chunk)
            return found.value()
        except OSError as exc:
            raise WorkspaceError(
                f"Could not read conflicted file {_quote_relpath(rel)}: {exc.strerror or 'read failed'}."
            ) from exc
        finally:
            os.close(fd)

    def _marked(self, rec: _Record, ctx: _Ctx, names: Sequence[str]) -> dict[str, bool]:
        """Which files have conflict markers, also when the worktree has them in another encoding, such as UTF-16."""
        marked = {name: self._has_markers(rec.path, name) for name in names}
        staged: dict[str, str] = {}
        for name in self._encoded(ctx, [name for name in names if not marked[name]]):
            fd = self._open_inside(rec.path, name)
            if fd is None:
                continue
            os.close(fd)
            blob = self._run(ctx, ["hash-object", "-w", "--", name], check=False)
            if blob.exit_code == 0:             # otherwise git cannot stage it either, and says so
                staged[name] = _line(blob.stdout)
        return {**marked, **dict(zip(staged, self._read_blobs(ctx, list(staged.values()), _Markers), strict=True))}

    def _read_blobs(self, ctx: _Ctx, shas: Sequence[str], reader: Callable[[], Any]) -> list[Any]:
        """What a reader says of each blob. In pieces: one that is small in git can be larger than the memory."""
        if not shas:
            return []
        readers = [reader() for _sha in shas]
        blobs = _Blobs(readers)
        self._run(
            ctx, ["cat-file", "--batch"], input="".join(f"{sha}\n" for sha in shas).encode(), max_output=4096,
            allow_truncated=True, on_stdout=blobs.feed,
        )
        if blobs.pending:
            raise WorkspaceError("Git cat-file did not give every file.")
        return [one.value() for one in readers]

    def _encoded(self, ctx: _Ctx, names: Sequence[str]) -> list[str]:
        """Those that git keeps in the worktree in another encoding."""
        if not names:
            return []
        found = self._run(
            ctx, ["check-attr", "--stdin", "-z", "working-tree-encoding"],
            input=b"".join(os.fsencode(name) + b"\0" for name in names), max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        return [
            _decode(name) for name, value in zip(found[::3], found[2::3], strict=False)
            if value.lower() not in (b"unspecified", b"utf-8", b"utf8")
        ]

    def _differences(self, ctx: _Ctx, old: str, new: str) -> list[str]:
        """The names that differ between two trees. A text file with LF in `new` where `old` has CRLF does not count:
        git turns them when it stages a file that was stored with CRLF."""
        listed = self._run(
            ctx, ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", old, new], max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        found: list[str] = []
        pairs: dict[str, tuple[str, str]] = {}
        for meta, raw_path in zip(listed[::2], listed[1::2], strict=False):
            old_mode, mode, before, after, _status = _decode(meta).removeprefix(":").split(" ")
            if old_mode == mode and mode.startswith("100"):
                pairs[_decode(raw_path)] = (before, after)
            else:
                found.append(_decode(raw_path))
        text = self._text_files(ctx, list(pairs))
        found += [name for name in pairs if name not in text]
        digests = iter(self._read_blobs(ctx, [sha for name in text for sha in pairs[name]], _Lines))
        found += [name for name, before, after in zip(text, digests, digests, strict=True) if after[0] not in before]
        return sorted(found)

    def _text_files(self, ctx: _Ctx, names: Sequence[str]) -> list[str]:
        """Those that git always stages with LF, by gitattributes(5). With `auto`, or only core.autocrlf, it leaves a
        file that was stored with CRLF as it is, so there another line ending is a change that somebody made."""
        if not names:
            return []
        listed = self._run(
            ctx, ["check-attr", "--stdin", "-z", "text", "crlf", "eol"],
            input=b"".join(os.fsencode(name) + b"\0" for name in names), max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        found = []
        for index, name in enumerate(names):
            text, crlf, eol = listed[9 * index + 2:9 * index + 9:3]
            says = next((value for value in (text, crlf) if value in (b"set", b"unset", b"auto", b"input")), None)
            if says in (b"set", b"input") or says is None and eol in (b"lf", b"crlf"):
                found.append(name)
        return found

    def _make_conflicted_files_readable(
        self, ctx: _Ctx, paths: list[str] | None = None,
    ) -> None:
        """Restore owner read access on unmerged or skipped files so abort can save them."""
        for rel in (self._unmerged(ctx) if paths is None else paths):
            parts = rel.split("/")
            if not parts or any(part in ("", ".", "..") for part in parts):
                continue
            try:
                root_fd = os.open(
                    ctx.cwd, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                )
            except OSError:
                continue
            fd: int | None = root_fd
            try:
                for part in parts[:-1]:
                    try:
                        child = os.open(
                            part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=fd,
                        )
                    except OSError:
                        break
                    finally:
                        if fd is not None:
                            os.close(fd)
                            fd = None
                    fd = child
                else:
                    try:
                        st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
                        if (
                            stat.S_ISREG(st.st_mode)
                            and st.st_uid == os.geteuid()
                            and stat.S_IMODE(st.st_mode) & 0o400 == 0
                        ):
                            os.chmod(
                                parts[-1],
                                stat.S_IMODE(st.st_mode) | 0o400,
                                dir_fd=fd,
                            )
                    except OSError:
                        pass
            finally:
                if fd is not None:
                    os.close(fd)

    def _check_unresolved(self, rec: _Record, ctx: _Ctx) -> None:
        bad = [name for name, marked in self._marked(rec, ctx, self._unmerged(ctx)).items() if marked]
        if bad:
            raise WorktreeRepairable(
                f"unresolved: conflict markers remain in {_many(bad)}. "
                "Resolve the conflicts, then try again."
            )

    def _check_encodings(self, rec: _Record, ctx: _Ctx, tree: str) -> None:
        """A merge writes the files with the attributes it has. If somebody then keeps others, a file that nobody wrote
        again is read in an encoding it is not in, and git stores wrong text without an error."""
        if not self._pending_merge(rec):
            return
        try:
            try:
                left = self._not_written_again(rec, ctx, self._rev_tree(ctx, "AUTO_MERGE"), tree)
            except WorkspaceError:
                # Nothing keeps that tree and its files for git: `git gc` deletes them. The merge gives them again.
                left = self._not_written_again(rec, ctx, self._merged_again(rec, ctx), tree)
        except WorkspaceError as exc:
            raise WorkspaceError(f"Could not check the encoding of the merged files: {exc}") from exc
        if left:
            raise WorktreeRepairable(
                "unresolved: .gitattributes changed after the merge wrote the files, and these are still as it wrote "
                f"them, so git would store wrong text: {_many(left)}. Write them again in the encoding that "
                ".gitattributes gives them now, or put the attributes back (a binary file needs -text), then try again."
            )

    def _merged_again(self, rec: _Record, ctx: _Ctx) -> str:
        """The merged tree of the pending merge, with every object of it in the repository."""
        head = self._one(ctx, ["rev-parse", "--verify", "HEAD^{commit}"])
        tip = self._one(ctx, ["rev-parse", "--verify", "MERGE_HEAD^{commit}"])
        return self._merge_apart(ctx, _Ctx(cwd=rec.repo, git_dir=rec.common_dir), head, tip)[0]

    def _not_written_again(self, rec: _Record, ctx: _Ctx, merged: str, tree: str) -> list[str]:
        """The files that git reads as something else than the merge had, with the bytes that the merge wrote."""
        listed = self._run(
            ctx, ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", merged, tree], max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        names = [_decode(name) for name in listed[1::2]]
        if not any(name.rsplit("/", 1)[-1] == ".gitattributes" for name in names):
            return []
        pairs: dict[str, tuple[str, str]] = {}
        for name, meta in zip(names, listed[::2], strict=False):
            old_mode, mode, before, after, _status = _decode(meta).removeprefix(":").split(" ")
            if old_mode.startswith("100") and mode.startswith("100") and before != after:
                pairs[name] = (before, after)
        digests = iter(self._read_blobs(ctx, [sha for pair in pairs.values() for sha in pair], _Lines))
        names = [               # other line endings are not wrong text
            name for name, before, after in zip(pairs, digests, digests, strict=True)
            if after[0] not in before and after[1] != before[1]
        ]
        if not names:
            return []
        # Written once more, not staged once more: with the old attributes git can fail on a file that is right now.
        own = self._tmp_dir / f"written-{uuid.uuid4().hex}"
        index = self._tmp_dir / f"index-{uuid.uuid4().hex}"
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            own.mkdir(mode=0o700)
            self._run(ctx, ["read-tree", merged], env_extra=env)
            self._run(
                ctx, ["checkout-index", "-z", "--stdin", f"--prefix={own}/"], env_extra=env,
                extra_global=(f"--attr-source={merged}",),
                input=b"".join(os.fsencode(name) + b"\0" for name in names),
            )
            return [name for name in names if self._same_bytes(own, rec.path, name)]
        finally:
            index.unlink(missing_ok=True)
            _remove_tree(own)

    def _same_bytes(self, written: Path, worktree: Path, name: str) -> bool:
        one = self._open_inside(written, name)
        if one is None:
            raise WorkspaceError(f"Git did not write {_quote_relpath(name)}.")
        with os.fdopen(one, "rb") as old:
            two = self._open_inside(worktree, name)
            if two is None:
                return False
            with os.fdopen(two, "rb") as new:
                if os.fstat(one).st_size != os.fstat(two).st_size:
                    return False
                while block := old.read(_READ_BLOCK):
                    if block != new.read(_READ_BLOCK):
                        return False
        return True

    def _pending_merge(self, rec: _Record) -> bool:
        return (rec.git_dir / "MERGE_HEAD").is_file()

    def _check_merge_head(self, rec: _Record, ctx: _Ctx) -> None:
        """MERGE_HEAD does not keep its commit for git: `git gc` deletes it when no branch has it any more."""
        try:
            tip = _decode(_read_regular(rec.git_dir / "MERGE_HEAD")).strip()
        except OSError:
            return
        if _HEX_OBJECT.fullmatch(tip) and self._rev(ctx, tip) is None:      # a power cut can leave it empty
            raise WorkspaceError(
                "The commit that is being merged is not in the repository any more: its branch was deleted or moved, "
                "and git cleaned the commit up. Abandon the merge, or restore the branch with that commit, and try "
                "again."
            )

    def _clear_stale_locks(self, repo: Path, common: Path, admin: Path | None, wt: Path, branch: str) -> None:
        """Remove the lock files that a killed worker's git left for this ticket; with them no commit ever works
        again. Only for the process that holds the ticket. That does not prove the old git is dead: the kernel frees
        the ticket's lock a moment before it kills the child. So this looks for the process, and waits for it."""
        base = os.path.realpath(common)

        def locks() -> list[Path]:
            results = common / "refs" / "factory-graph"
            found = [common / "refs" / "heads" / f"{branch}.lock", results / "merge" / f"{wt.name}.lock"]
            found += (results / "discarded" / branch).glob("*.lock")
            if admin is not None:
                found += [admin / f"{name}.lock" for name in ("index", "HEAD", "ORIG_HEAD", "AUTO_MERGE")]
                found += admin.glob("MERGE_*.lock")
            return [path for path in found if os.path.lexists(path)]

        def wait_for_git() -> None:
            until = time.monotonic() + _DYING_GIT_S
            while there := locks():     # without one, nobody is in the way
                in_repo = any(path.parent != admin for path in there)
                pid = _running_git(repo if in_repo else None, common, admin, wt)
                if pid is None:
                    return
                if time.monotonic() > until:
                    raise WorkspaceError(f"Another git (process {pid}) is still working on this ticket.")
                time.sleep(0.02)

        wait_for_git()
        stale = {path: _identity(path) for path in locks()}
        if not stale:
            return
        # A git that started just now, or one that /proc does not show as working here, changes them meanwhile.
        time.sleep(_STALE_LOCK_S)
        wait_for_git()
        for path, identity in stale.items():
            if _identity(path) != identity:
                continue
            if os.path.realpath(path.parent) != os.path.join(base, path.parent.relative_to(common)):
                raise WorkspaceError(
                    f"There is a leftover lock file behind a symbolic link; remove it by hand: {path}."
                )
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                raise WorkspaceError(f"Could not remove the leftover lock file {path}: {exc}.") from exc

    # --- repository checks -----------------------------------------------

    def _discover(self, repo: Path) -> tuple[Path, Path, Path]:
        if not repo.exists() or not repo.is_dir():
            raise WorkspaceError("Not a git repository: the path does not exist.")
        if not (repo / ".git").exists() and (repo / "HEAD").is_file() and (repo / "objects").is_dir():
            raise WorkspaceError("Bare repositories are not supported.")
        res = self._run(
            _Ctx(cwd=repo, git_dir=None, work_tree=None),  # type: ignore[arg-type]
            ["rev-parse", "--is-bare-repository", "--is-inside-work-tree"], check=False,
        )
        if res.exit_code != 0:
            raise WorkspaceError("Not a git repository.")
        flags = [_decode(x).strip() for x in res.stdout.splitlines()]
        if flags and flags[0] == "true":
            raise WorkspaceError("Bare repositories are not supported.")
        if len(flags) < 2 or flags[1] != "true":
            raise WorkspaceError("The repository has no working tree.")
        boot = _Ctx(cwd=repo, git_dir=None, work_tree=None)  # type: ignore[arg-type]
        top = self._one(boot, ["rev-parse", "--show-toplevel"])
        root = Path(top)
        git_dir = Path(self._one(boot, ["rev-parse", "--path-format=absolute", "--absolute-git-dir"]))
        common = Path(self._one(boot, ["rev-parse", "--path-format=absolute", "--git-common-dir"]))
        root = root.resolve()
        repo_ctx = _Ctx(cwd=root, git_dir=git_dir, work_tree=root)
        if self._rev(repo_ctx, "HEAD") is None:
            raise WorkspaceError("The repository is empty: there are no commits yet.")
        return root, git_dir, common

    def _attr_check_git_dir(self, ctx: _Ctx) -> tuple[Path, Path]:
        common = Path(self._one(
            ctx, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        ))
        fmt = self._one(ctx, ["rev-parse", "--show-object-format"]).strip() or "sha1"
        if not re.fullmatch(r"[a-z0-9]+", fmt):
            fmt = "sha1"
        target = self._meta_dir / f"attr-check-{fmt}.git"
        lock_path = self._meta_dir / f"attr-check-{fmt}.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        trash: Path | None = None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if self._attr_check_git_dir_state(target) is not False:
                return target, common / "objects"
            if os.path.lexists(target):
                try:
                    st = os.lstat(target)
                    mode = stat.S_IMODE(st.st_mode)
                    if (
                        stat.S_ISDIR(st.st_mode)
                        and st.st_uid == os.geteuid()
                        and mode & 0o700 != 0o700
                    ):
                        os.chmod(target, mode | 0o700)
                except OSError:
                    pass
                trash = self._tmp_dir / f"attr-check-old-{uuid.uuid4().hex}.git"
                try:
                    os.rename(target, trash)
                except OSError as exc:
                    raise WorkspaceError(
                        "Could not move the damaged attribute check repository: "
                        f"{exc.strerror or exc}."
                    ) from exc
            temp = self._tmp_dir / f"attr-check-{uuid.uuid4().hex}.git"
            try:
                argv = [self._git_bin()]
                for conf in _GLOBAL_FLAGS:
                    argv.extend(["-c", conf])
                argv.extend([
                    "init", "-q", "--bare", "--template=",
                    f"--object-format={fmt}", str(temp),
                ])
                res = proc.run(
                    argv, env=_env(), cwd=self._meta_dir, timeout_s=self._time_left(),
                    max_output=_LIST_CAP,
                )
                if res.timed_out:
                    raise WorkspaceError("Git init timed out.")
                if res.exit_code != 0:
                    raise WorkspaceError(
                        "Could not prepare the attribute check repository: "
                        f"{_short_error(res)}."
                    )
                try:
                    os.rename(temp, target)
                except OSError:
                    if self._attr_check_git_dir_state(target) is not True:
                        raise
            finally:
                if temp.exists():
                    _remove_tree(temp)
            return target, common / "objects"
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)
            if trash is not None and (trash.exists() or trash.is_symlink()):
                _remove_tree(trash)

    def _attr_check_git_dir_state(self, target: Path) -> bool | None:
        """True when healthy, False when damaged, None when the check itself failed."""
        try:
            if not (target / "HEAD").is_file() or not (target / "config").is_file():
                return False
        except PermissionError:
            return False
        except OSError:
            return None
        argv = [self._git_bin()]
        for conf in _GLOBAL_FLAGS:
            argv.extend(["-c", conf])
        argv.extend(["--git-dir", str(target), "rev-parse", "--git-dir"])
        try:
            res = proc.run(
                argv, env=_env(), cwd=self._meta_dir, timeout_s=self._time_left(),
                max_output=_LIST_CAP,
            )
        except OSError:
            return None
        if res.timed_out:
            return None
        return res.exit_code == 0

    def _find_filter_attribute(self, ctx: _Ctx, commit: str) -> str | None:
        res = self._run(
            ctx,
            ["ls-tree", "-r", "-z", "--full-tree", commit],
            max_output=_LIST_CAP,
        )
        raw_paths: list[bytes] = []
        attr_blobs: list[tuple[str, str]] = []
        for entry in res.stdout.split(b"\0"):
            if not entry:
                continue
            meta, sep, raw_path = entry.partition(b"\t")
            if not sep:
                continue
            raw_paths.append(raw_path)
            parts = meta.split(b" ")
            path = _decode(raw_path)
            if (
                len(parts) >= 3
                and parts[1] == b"blob"
                and path.rsplit("/", 1)[-1] == ".gitattributes"
            ):
                attr_blobs.append((path, _decode(parts[2])))
        if not raw_paths:
            return None
        attr_dir, objects = self._attr_check_git_dir(ctx)
        attr_ctx = _Ctx(cwd=attr_dir, git_dir=attr_dir)
        check = self._run(
            attr_ctx,
            ["check-attr", f"--source={commit}", "--stdin", "-z", "filter"],
            extra_global=("-c", "core.attributesFile=/dev/null"),
            env_extra={
                "GIT_OBJECT_DIRECTORY": str(objects),
                "GIT_ATTR_NOSYSTEM": "1",
            },
            input=b"\0".join(raw_paths) + b"\0",
            max_output=_LIST_CAP,
        )
        tokens = check.stdout.split(b"\0")
        filter_path: str | None = None
        for index in range(0, len(tokens) - 2, 3):
            path_token = tokens[index]
            if not path_token:
                continue
            value = tokens[index + 2]
            if value not in (b"unspecified", b"unset"):
                filter_path = _decode(path_token)
                break
        paths = [_decode(entry) for entry in raw_paths]
        attributes = [
            path for path in paths
            if path.rsplit("/", 1)[-1] == ".gitattributes"
        ]
        if filter_path is None:
            # No current path matches; still refuse a filter= declaration in a tree
            # .gitattributes, using git's whitespace and double-quote rules.
            checked: set[str] = set()
            for path, blob in attr_blobs:
                if blob in checked:
                    continue
                checked.add(blob)
                blob_res = self._run(ctx, ["cat-file", "blob", blob])
                if self._attributes_use_filter(blob_res.stdout):
                    return path
            return None
        if not attributes:
            return filter_path

        def closeness(path: str) -> tuple[int, str]:
            path_parts = path.split("/")[:-1]
            filter_parts = filter_path.split("/")[:-1]
            common = 0
            for left, right in zip(path_parts, filter_parts):
                if left != right:
                    break
                common += 1
            return common, path

        blob_by_path = dict(attr_blobs)
        uses_filter_cache: dict[str, bool] = {}
        defining: list[str] = []
        for path in attributes:
            prefix = path[:-len(".gitattributes")]
            if prefix and not filter_path.startswith(prefix):
                continue
            blob = blob_by_path.get(path)
            if blob is None:
                continue
            if blob not in uses_filter_cache:
                blob_res = self._run(ctx, ["cat-file", "blob", blob])
                uses_filter_cache[blob] = self._attributes_use_filter(blob_res.stdout)
            if uses_filter_cache[blob]:
                defining.append(path)
        if defining:
            return max(defining, key=closeness)
        return max(attributes, key=closeness)

    def _check_filter_attributes(self, ctx: _Ctx, commit: str) -> None:
        path = self._find_filter_attribute(ctx, commit)
        if path is not None:
            raise WorkspaceError(
                f"This repository uses filter= attributes in {_quote_relpath(path)}; "
                "filter drivers such as Git LFS are not supported."
            )

    @staticmethod
    def _attributes_use_filter(content: bytes) -> bool:
        for raw_line in content.split(b"\n"):
            if not raw_line.strip() or raw_line.lstrip().startswith(b"#"):
                continue
            index = 0
            length = len(raw_line)
            while index < length and raw_line[index] in b" \t\r":
                index += 1
            if index >= length:
                continue
            if raw_line[index] == ord('"'):
                # Only a pattern that starts with a quote is C-style quoted; a quote
                # or backslash later in the pattern is a literal character.
                pattern_start = index
                index += 1
                closed = False
                while index < length:
                    char = raw_line[index]
                    index += 1
                    if char == ord('"'):
                        closed = True
                        break
                    if char == ord("\\") and index < length:
                        index += 1
                if not closed:
                    # Git treats an unclosed quote as a literal character in the pattern.
                    index = pattern_start
                    while index < length and raw_line[index] not in b" \t\r":
                        index += 1
            else:
                while index < length and raw_line[index] not in b" \t\r":
                    index += 1
            while index < length:
                while index < length and raw_line[index] in b" \t\r":
                    index += 1
                if index >= length:
                    break
                start = index
                while index < length and raw_line[index] not in b" \t\r":
                    index += 1
                token = raw_line[start:index]
                if token == b"filter" or token.startswith(b"filter="):
                    return True
        return False

    def _start_commit(self, common_ctx: _Ctx, repo_ctx: _Ctx) -> str:
        ref = f"refs/heads/{self._integration_branch}"
        sha = self._rev(common_ctx, ref)
        if sha is not None:
            return sha
        sym = self._run(
            common_ctx, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], check=False,
        )
        if sym.exit_code == 0:
            target = _line(sym.stdout).strip()
            prefix = "refs/remotes/origin/"
            if target.startswith(prefix):
                short = target[len(prefix):]
                for candidate in (f"refs/heads/{short}", target):
                    found = self._rev(common_ctx, candidate)
                    if found is not None:
                        return found
        for name in ("main", "master", "trunk"):
            found = self._rev(common_ctx, f"refs/heads/{name}")
            if found is not None:
                return found
        found = self._rev(repo_ctx, "HEAD")
        if found is not None:
            return found
        raise WorkspaceError("Could not determine a starting commit for the ticket branch.")

    def _merge_base(self, ctx: _Ctx, left: str, right: str) -> str | None:
        res = self._run(ctx, ["merge-base", left, right], check=False)
        if res.exit_code != 0:
            return None
        return _line(res.stdout)

    def _base_for_ref(self, common_ctx: _Ctx, repo_ctx: _Ctx, ref: str) -> str | None:
        tip = self._rev(common_ctx, ref)
        if tip is None:
            return None
        integration = self._rev(common_ctx, f"refs/heads/{self._integration_branch}")
        if integration is not None:
            base = self._merge_base(common_ctx, tip, integration)
            if base is not None:
                return base
        start = self._start_commit(common_ctx, repo_ctx)
        base = self._merge_base(common_ctx, tip, start)
        return base or tip

    def _read_gitfile(self, path: Path) -> tuple[bytes, Path]:
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise WorkspaceError("The worktree .git file is missing.") from exc
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceError("The worktree .git entry is not a regular file.")
        try:
            content = _read_regular(path)
        except OSError as exc:
            raise WorkspaceError(f"Could not read the worktree .git file: {exc}.") from exc
        prefix = b"gitdir: "
        if not content.startswith(prefix):
            raise WorkspaceError("The worktree .git file has unexpected content.")
        raw = content[len(prefix):]
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        target = Path(_decode(raw))
        if not target.is_absolute():
            target = (path.parent / target).resolve()
        return content, target

    def _finish_checkout(self, rec: _Record) -> None:
        info = WorkspaceInfo(path=rec.path, branch=rec.branch, base_sha=rec.base_sha)
        self._validate_root(info)
        self._secure_record(rec)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        self._checkout_all(ctx, self._rev_tree(ctx, "HEAD"))

    @staticmethod
    def _is_partial_worktree_dir(wt: Path) -> bool:
        if not wt.is_dir() or wt.is_symlink():
            return False
        try:
            entries = list(wt.iterdir())
        except OSError:
            return False
        for entry in entries:
            if entry.name != ".git":
                return False
            try:
                st = os.lstat(entry)
            except OSError:
                return False
            if not stat.S_ISREG(st.st_mode):
                return False
        return True

    @staticmethod
    def _admin_for_worktree(common_dir: Path, wt: Path) -> Path | None:
        parent = common_dir / "worktrees"
        try:
            children = list(parent.iterdir())
        except OSError:
            return None
        target = os.path.normpath(str(wt / ".git"))
        for child in children:
            if not child.is_dir():
                continue
            try:
                raw = _read_regular(child / "gitdir")
            except OSError:
                continue
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            value = _decode(raw)
            if os.path.isabs(value):
                candidates = [os.path.normpath(value)]
            else:
                candidates = [
                    os.path.normpath(str(child / value)),
                    os.path.normpath(str(parent.parent.parent / value)),
                ]
            if target in candidates:
                return child
        return None

    def _clear_partial_worktree(self, common_ctx: _Ctx, common_dir: Path, wt: Path) -> None:
        self._run(common_ctx, ["worktree", "unlock", str(wt)], check=False)
        git_file = wt / ".git"
        if git_file.exists() or git_file.is_symlink():
            try:
                st = os.lstat(git_file)
            except OSError as exc:
                raise WorkspaceError(f"Could not inspect {git_file}: {exc}.") from exc
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceError(
                    f"Refusing to remove partial worktree {wt}: {git_file} is not a regular file."
                )
            git_file.unlink()
        if wt.is_dir():
            try:
                wt.rmdir()
            except OSError as exc:
                raise WorkspaceError(
                    f"Refusing to remove non-empty directory {wt}: remove it manually."
                ) from exc
        elif wt.exists() or wt.is_symlink():
            raise WorkspaceError(f"Refusing to remove partial worktree path {wt}.")
        self._run(common_ctx, ["worktree", "prune", "--expire", "now"], check=False)
        admin = self._admin_for_worktree(common_dir, wt)
        if admin is not None:
            try:
                shutil.rmtree(admin)
            except OSError as exc:
                raise WorkspaceError(
                    f"Could not clear partial worktree registration {admin}: {exc}."
                ) from exc
        remaining, _ = self._find_worktree(common_ctx, wt)
        if remaining is not None:
            raise WorkspaceError("Could not clear the partial worktree registration.")

    def _reset_worktree_to_head(
        self, rec: _Record, ctx: _Ctx, head_tree: str, *, clean: bool = True,
    ) -> None:
        if clean:                       # also what the index has and .gitignore names, which `clean` leaves
            self._run(ctx, ["read-tree", "--reset", "-u", "HEAD"], extra_global=(f"--attr-source={head_tree}",))
        self._checkout_all(ctx, head_tree)
        if clean:
            self._run(ctx, ["clean", "-fdq"])

    def _checkout_all(self, ctx: _Ctx, tree: str) -> None:
        """Every file again: git trusts what the index says of a file, even if other attributes wrote it."""
        self._run(ctx, ["read-tree", tree])
        self._run(ctx, ["checkout-index", "--all", "--force"], extra_global=(f"--attr-source={tree}",))

    def _next_discard_ref(self, common_ctx: _Ctx, branch: str) -> str:
        prefix = f"refs/factory-graph/discarded/{branch}/"
        res = self._run(
            common_ctx, ["for-each-ref", "--format=%(refname)", prefix],
            max_output=_LIST_CAP,
        )
        largest = 0
        for raw in res.stdout.splitlines():
            name = _decode(raw)
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix):]
            if suffix.isdigit():
                largest = max(largest, int(suffix))
        return f"{prefix}{largest + 1}"

    def _append_discard_log(self, ref: str, commit: str, branch: str) -> None:
        path = self._meta_dir / "discarded.log"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, f"{ref} {commit} {branch}\n".encode("utf-8", "replace"))
        finally:
            os.close(fd)

    def _save_discarded(
        self, ctx: _Ctx, common_ctx: _Ctx, ws: WorkspaceInfo, tree: str, head: str,
    ) -> str:
        ref = self._next_discard_ref(common_ctx, ws.branch)
        message = f"factory-graph: discarded uncommitted worktree changes from {ws.branch}"
        commit = self._one(
            ctx, ["commit-tree", tree, "-p", head, "-m", message],
            conf=self._identity_conf(ctx),
        )
        prefix = ref.rsplit("/", 1)[0] + "/"
        number = int(ref.rsplit("/", 1)[1])
        zeros = "0" * len(head)
        last = None
        for _ in range(32):
            last = self._run(
                common_ctx,
                [
                    "update-ref", "--create-reflog", "-m",
                    f"factory-graph: discarded worktree changes from {ws.branch}",
                    ref, commit, zeros,
                ],
                check=False,
            )
            if last.exit_code == 0:
                self._append_discard_log(ref, commit, ws.branch)
                return ref
            if self._rev(common_ctx, ref) is not None:
                number += 1
                ref = f"{prefix}{number}"
                continue
            break
        detail = _short_error(last) if last is not None else "failed"
        raise WorkspaceError(
            f"Could not save discarded worktree changes under {ref}: {detail}."
        )

    # --- Workspace protocol ----------------------------------------------

    @_scoped
    def prepare(self, ticket_id: str, title: str, repo: Path) -> WorkspaceInfo:
        if not ticket_id or "/" in ticket_id or ticket_id in (".", "..") or "\0" in ticket_id:
            raise WorkspaceError("Invalid ticket id for a worktree.")
        repo_path = Path(repo)
        branch = f"factory/{ticket_id}"
        wt = self._worktrees_dir / ticket_id
        try:
            known = self._ticket_record(ticket_id)
        except WorkspaceError:          # an unreadable record; it is written again below
            known = None
        if known is not None:
            admin = self._admin_for_worktree(known.common_dir, wt)
            self._clear_stale_locks(known.repo, known.common_dir, admin, wt, branch)
        root, repo_git_dir, common_dir = self._discover(repo_path)
        if known is None:               # killed before it wrote the record, or new
            self._clear_stale_locks(root, common_dir, self._admin_for_worktree(common_dir, wt), wt, branch)
        repo_ctx = _Ctx(cwd=root, git_dir=repo_git_dir, work_tree=root)
        common_ctx = _Ctx(cwd=root, git_dir=common_dir)

        head = self._rev(repo_ctx, "HEAD")
        assert head is not None
        self._check_filter_attributes(repo_ctx, head)
        integ = self._rev(common_ctx, f"refs/heads/{self._integration_branch}")
        if integ is not None and integ != head:
            self._check_filter_attributes(common_ctx, integ)

        ref = f"refs/heads/{branch}"
        entry, _ = self._find_worktree(common_ctx, wt)

        if entry is not None and not (wt.exists() or wt.is_symlink()):
            self._clear_partial_worktree(common_ctx, common_dir, wt)
            entry, _ = self._find_worktree(common_ctx, wt)

        if entry is not None:
            if not wt.is_dir() or wt.is_symlink():
                raise WorkspaceError(f"The worktree path exists but is not a directory: {wt}.")
            partial_dir = self._is_partial_worktree_dir(wt)
            admin_hint = self._admin_for_worktree(common_dir, wt)
            head_value = entry.get("HEAD", "")
            incomplete = (
                "locked" in entry
                or not head_value.strip("0")
                or (admin_hint is not None and not (admin_hint / "HEAD").is_file())
            )
            if incomplete:
                if partial_dir:
                    self._clear_partial_worktree(common_ctx, common_dir, wt)
                    entry = None
                else:
                    raise WorkspaceError(
                        f"The registered worktree is incomplete; remove it manually: {wt}."
                    )

        if entry is not None:
            try:
                content, admin = self._read_gitfile(wt / ".git")
            except WorkspaceError:
                if self._is_partial_worktree_dir(wt):
                    self._clear_partial_worktree(common_ctx, common_dir, wt)
                    entry = None
                else:
                    raise
            if entry is not None:
                admin_parent = (common_dir / "worktrees").resolve()
                try:
                    admin_resolved = admin.resolve()
                except OSError as exc:
                    raise WorkspaceError("Could not resolve the worktree gitdir.") from exc
                if admin_resolved.parent != admin_parent:
                    raise WorkspaceError("The worktree .git file points outside this repository.")
                if entry.get("branch") != ref:
                    raise WorkspaceError("The registered worktree is on a different branch.")
                previous = self._records.get(wt)
                if previous is None:
                    meta = self._meta_path(wt)
                    if meta.is_file():
                        try:
                            previous = _Record.from_json(json.loads(meta.read_text("utf-8")))
                        except (ValueError, KeyError, OSError):
                            previous = None
                if previous is not None and previous.git_file != content:
                    raise WorkspaceError(
                        "The worktree root .git file does not match its creation record."
                    )
                branch_tip = self._rev(common_ctx, ref)
                if branch_tip is not None and branch_tip not in (head, integ):
                    self._check_filter_attributes(common_ctx, branch_tip)
                base = previous.base_sha if previous is not None else (
                    self._base_for_ref(common_ctx, repo_ctx, ref) or head
                )
                needs_checkout = (
                    (previous.checkout_pending if previous is not None else False)
                    or not (admin_resolved / "index").is_file()
                )
                rec = _Record(
                    path=wt, branch=branch, git_dir=admin_resolved, common_dir=common_dir,
                    repo=root, git_file=content, base_sha=base,
                    checkout_pending=needs_checkout,
                )
                self._save_record(rec)
                if needs_checkout:
                    self._finish_checkout(rec)
                    rec = replace(rec, checkout_pending=False)
                    self._save_record(rec)
                info = WorkspaceInfo(path=wt, branch=branch, base_sha=base)
                self._validate_root(info)
                self._secure_record(rec)
                return info

        if entry is None and (wt.exists() or wt.is_symlink()):
            partial_branch = self._rev(common_ctx, ref)
            partial_admin = self._admin_for_worktree(common_dir, wt)
            if (
                wt.is_dir()
                and not wt.is_symlink()
                and self._is_partial_worktree_dir(wt)
                and (partial_branch is not None or partial_admin is not None)
            ):
                self._clear_partial_worktree(common_ctx, common_dir, wt)
            else:
                raise WorkspaceError(
                    f"Refusing to touch foreign directory {wt}: "
                    "it is not a registered worktree of this repository."
                )

        start = self._start_commit(common_ctx, repo_ctx)
        if start not in (head, integ):
            self._check_filter_attributes(common_ctx, start)
        branch_tip = self._rev(common_ctx, ref)
        if branch_tip is not None and branch_tip not in (head, integ, start):
            self._check_filter_attributes(common_ctx, branch_tip)
        wt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if branch_tip is None:
            self._run(
                common_ctx,
                ["worktree", "add", "--no-checkout", "--no-track", "-b", branch, str(wt), start],
            )
            base = start
        else:
            self._run(common_ctx, ["worktree", "add", "--no-checkout", str(wt), branch])
            base = self._base_for_ref(common_ctx, repo_ctx, ref) or branch_tip
        content, admin = self._read_gitfile(wt / ".git")
        admin_parent = (common_dir / "worktrees").resolve()
        admin_resolved = admin.resolve()
        if admin_resolved.parent != admin_parent:
            raise WorkspaceError("The created worktree has an unexpected gitdir.")
        rec = _Record(
            path=wt, branch=branch, git_dir=admin_resolved, common_dir=common_dir,
            repo=root, git_file=content, base_sha=base, checkout_pending=True,
        )
        self._save_record(rec)
        self._finish_checkout(rec)
        rec = replace(rec, checkout_pending=False)
        self._save_record(rec)
        info = WorkspaceInfo(path=wt, branch=branch, base_sha=base)
        self._validate_root(info)
        self._secure_record(rec)
        return info

    def _detach_plain_gitlinks(self, rec: _Record, ctx: _Ctx, env: dict[str, str]) -> None:
        res = self._run(ctx, ["ls-files", "-s", "-z"], env_extra=env, max_output=_LIST_CAP)
        remove: list[str] = []
        for entry in res.stdout.split(b"\0"):
            if not entry:
                continue
            meta, sep, raw_path = entry.partition(b"\t")
            if not sep:
                continue
            parts = meta.split(b" ")
            if len(parts) < 2 or parts[0] != b"160000":
                continue
            path = _decode(raw_path)
            target = rec.path / path
            try:
                st = os.lstat(target)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    entries = list(os.scandir(target))
                except OSError:
                    entries = [target]
                if not entries:
                    continue
            remove.append(path)
        if remove:
            self._run(
                ctx, ["update-index", "--force-remove", "--", *remove], env_extra=env,
            )

    def _add_all(
        self, ctx: _Ctx, *, env_extra: dict[str, str] | None = None,
        ignore_errors: bool = False,
    ) -> None:
        args = ["add", "-A"]
        if ignore_errors:
            args.append("--ignore-errors")
        res = self._run(ctx, args, env_extra=env_extra, check=False)
        if res.exit_code == 0:
            return
        message = _short_error(res)
        if ignore_errors and res.exit_code == 1:
            print(
                f"[workspace] left out worktree paths git refused: {message}",
                file=sys.stderr, flush=True,
            )
            return
        if _add_error_names_path(res):
            raise WorktreeRepairable(
                f"Git add failed: {message}. Remove or rename the path it names, "
                "then try again."
            )
        raise WorkspaceError(f"Git add failed: {message}.")

    def _worktree_tree(
        self, rec: _Record, ctx: _Ctx, *, ignore_add_errors: bool = False,
        skipped: list[str] | None = None, read_again: bytes = b"",
    ) -> str:
        """`read_again`: index entries whose file git must not take as unchanged because of its times."""
        temp = self._tmp_dir / f"index-{uuid.uuid4().hex}"
        lock = temp.with_name(temp.name + ".lock")
        real = rec.git_dir / "index"
        try:
            if real.is_file():
                real_stat = real.stat()
                shutil.copyfile(real, temp)
                os.utime(temp, ns=(real_stat.st_atime_ns, real_stat.st_mtime_ns))
            env = {"GIT_INDEX_FILE": str(temp)}
            if read_again:
                self._run(ctx, ["update-index", "-z", "--index-info"], input=read_again, env_extra=env)
            self._detach_plain_gitlinks(rec, ctx, env)
            self._add_all(ctx, env_extra=env, ignore_errors=ignore_add_errors)
            if skipped is not None and ignore_add_errors:
                # Ask git, not its error text, which tracked and untracked paths it left out.
                found = self._run(
                    ctx,
                    ["diff-files", "--name-only", "-z", "--ignore-submodules=all"],
                    env_extra=env, max_output=_LIST_CAP,
                )
                others = self._run(
                    ctx, ["ls-files", "--others", "--exclude-standard", "-z"],
                    env_extra=env, max_output=_LIST_CAP,
                )
                for raw in found.stdout.split(b"\0") + others.stdout.split(b"\0"):
                    path = _decode(raw)
                    if path and path not in skipped:
                        skipped.append(path)
            return self._one(ctx, ["write-tree"], env_extra=env)
        finally:
            for path in (temp, lock):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

    @_scoped
    def snapshot(self, ws: WorkspaceInfo) -> str:
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        self._check_merge_head(rec, ctx)
        self._check_unresolved(rec, ctx)
        tree = self._worktree_tree(rec, ctx)
        bad = self._find_filter_attribute(ctx, tree)
        if bad is not None:
            raise WorktreeRepairable(
                f"This tree adds filter= attributes in {_quote_relpath(bad)}; "
                "filter drivers such as Git LFS are not supported. Remove that attribute and try again."
            )
        self._check_encodings(rec, ctx, tree)
        return tree

    def _validate_tree(self, tree: str) -> None:
        if not _HEX_OBJECT.fullmatch(tree):
            raise WorkspaceError(f"Invalid tree id: {tree!r}.")

    def _validate_relpath(self, path: str) -> str:
        if not path or "\0" in path or os.path.isabs(path):
            raise WorkspaceError("Invalid path for diff.")
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise WorkspaceError("Invalid path for diff.")
        if any(part.lower() == ".git" for part in parts):
            raise WorkspaceError("Invalid path for diff.")
        return path

    @_scoped
    def diff(
        self, ws: WorkspaceInfo, path: str | None = None, max_chars: int = 200_000,
    ) -> DiffResult:
        rec = self._assert_safe(ws)
        if path is not None:
            path = self._validate_relpath(path)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        snap_tree = self.snapshot(ws)
        integration = self._rev(common_ctx, f"refs/heads/{self._integration_branch}")
        head = self._rev(ctx, "HEAD")
        if head is None:
            raise WorkspaceError("The ticket worktree has no commit.")
        left_commit: str
        if self._pending_merge(rec):
            left_commit = integration or rec.base_sha
        elif integration is not None:
            base = self._merge_base(ctx, head, integration)
            if base is None:
                raise WorkspaceError("The ticket branch has no common ancestor with the integration branch.")
            left_commit = base
        else:
            base = self._merge_base(ctx, head, rec.base_sha)
            left_commit = base or rec.base_sha
        tail = [self._rev_tree(ctx, left_commit), snap_tree]
        if path is not None:
            tail += ["--", path]
        return self._diff_trees(ctx, tail, max_chars)

    @_scoped
    def diff_tree(self, ws: WorkspaceInfo, tree: str, max_chars: int = 200_000) -> DiffResult:
        """From the start of the ticket to a snapshot taken before. It does not look at the worktree, which a
        command may be changing."""
        rec = self._validate_root(ws)
        self._validate_tree(tree)
        ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        return self._diff_trees(ctx, [self._rev_tree(ctx, rec.base_sha), tree], max_chars)

    def _diff_trees(self, ctx: _Ctx, tail: list[str], max_chars: int) -> DiffResult:
        empty = self._empty_tree(ctx)
        base_args = [
            "diff", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
            "--ignore-submodules=none", "--no-renames",
        ]
        files_res = self._run(
            ctx, [*base_args, "--name-only", "-z", *tail],
            extra_global=(f"--attr-source={empty}",), max_output=_LIST_CAP,
        )
        files = tuple(sorted(
            _decode(item) for item in files_res.stdout.split(b"\0") if item
        ))
        text_res = self._run(
            ctx, [*base_args, "-U3", *tail], extra_global=(f"--attr-source={empty}",),
            allow_truncated=True,
        )
        text = text_res.stdout.decode("utf-8", "replace")
        truncated = text_res.truncated or len(text) > max_chars
        if truncated:
            text = text[:max_chars]
        return DiffResult(files=files, text=text, truncated=truncated)

    def cleanup_exports(self) -> tuple[str, ...]:
        """Remove export folders left by killed workers unless a live process holds the lock."""
        errors: list[str] = []
        try:
            entries = list(os.scandir(self._exports_dir))
        except FileNotFoundError:
            return ()
        except OSError as exc:
            return (f"could not read the export directory: {exc.strerror or exc}",)
        for entry in entries:
            name = entry.name
            if not name.startswith("export-"):
                continue
            lock_path = self._exports_dir / f".{name}.lock"
            lock_fd: int | None = None
            try:
                lock_fd = _acquire_export_lock(lock_path, blocking=False)
                if lock_fd is None:
                    continue
                path = self._exports_dir / name
                if path.exists() or path.is_symlink():
                    errors.extend(_remove_tree(path))
                if not (path.exists() or path.is_symlink()) and _same_file(lock_fd, lock_path):
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
            except OSError as exc:
                errors.append(f"could not clean up export {name}: {exc.strerror or exc}")
            finally:
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
        # Orphan lock files left by a cleanup that failed after removing the folder.
        try:
            for entry in os.scandir(self._exports_dir):
                if not (entry.name.startswith(".export-") and entry.name.endswith(".lock")):
                    continue
                folder_name = entry.name[1:-5]
                if (self._exports_dir / folder_name).exists():
                    continue
                lock_fd = None
                try:
                    lock_fd = os.open(entry.path, os.O_RDWR)
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if _same_file(lock_fd, Path(entry.path)):
                        os.unlink(entry.path)
                except OSError:
                    pass
                finally:
                    if lock_fd is not None:
                        os.close(lock_fd)
        except OSError:
            pass
        return tuple(errors)

    @_scoped
    @contextmanager
    def export(self, ws: WorkspaceInfo, tree: str) -> Iterator[Path]:
        self._validate_tree(tree)
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        temp = self._tmp_dir / f"export-{uuid.uuid4().hex}"
        lock = temp.with_name(temp.name + ".lock")
        name = f"export-{uuid.uuid4().hex}"
        export_dir = self._exports_dir / name
        lock_path = self._exports_dir / f".{name}.lock"
        lock_fd = _acquire_export_lock(lock_path, blocking=True)
        assert lock_fd is not None
        try:
            os.mkdir(export_dir, 0o700)
            env = {"GIT_INDEX_FILE": str(temp)}
            self._run(ctx, ["read-tree", tree], env_extra=env)
            self._run(
                ctx,
                ["checkout-index", "--all", "--force", f"--prefix={export_dir}{os.sep}"],
                env_extra=env,
                extra_global=(f"--attr-source={tree}",),
            )
            yield export_dir
        finally:
            cleanup_errors: list[str] = []
            try:
                if export_dir.exists() or export_dir.is_symlink():
                    cleanup_errors.extend(_remove_tree(export_dir))
            except Exception as exc:
                cleanup_errors.append(str(exc))
            for path in (temp, lock):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            if not cleanup_errors and _same_file(lock_fd, lock_path):
                try:
                    lock_path.unlink()
                except OSError:
                    pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
            if cleanup_errors:
                print(
                    "[workspace] could not remove the exported source: "
                    + "; ".join(cleanup_errors[:3]),
                    file=sys.stderr, flush=True,
                )

    def _identity_conf(self, ctx: _Ctx) -> tuple[str, ...]:
        conf: list[str] = []
        for key, fallback in (
            ("user.name", "factory-graph"),
            ("user.email", "factory-graph@localhost"),
        ):
            res = self._run(ctx, ["config", "--get", key], check=False)
            value = _line(res.stdout).strip() if res.exit_code == 0 else ""
            if not value:
                conf.append(f"{key}={fallback}")
        return tuple(conf)

    @_scoped
    def commit(self, ws: WorkspaceInfo, message: str, expected_tree: str) -> str:
        self._validate_tree(expected_tree)
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        tree = self.snapshot(ws)
        if tree != expected_tree:
            raise WorkspaceError(
                f"Commit refused: expected tree {expected_tree}, but the worktree is {tree}."
            )
        pending = self._pending_merge(rec)
        head = self._rev(ctx, "HEAD")
        if head is None:
            raise WorkspaceError("The ticket worktree has no commit.")
        if not pending:
            head_tree = self._rev_tree(ctx, "HEAD")
            if head_tree == expected_tree:
                index_clean = self._run(
                    ctx, ["diff-index", "--cached", "--quiet", "HEAD", "--"], check=False,
                )
                if index_clean.exit_code == 0:
                    return head
                if index_clean.exit_code not in (0, 1):
                    raise WorkspaceError(f"Could not check the index: {_short_error(index_clean)}.")
        self._detach_plain_gitlinks(rec, ctx, {})
        self._add_all(ctx)
        real_tree = self._one(ctx, ["write-tree"])
        if real_tree != expected_tree:
            raise WorkspaceError(
                f"Commit refused: the index tree {real_tree} does not match {expected_tree}."
            )
        conf = self._identity_conf(ctx)
        self._run(
            ctx,
            ["commit", "--file=-", "--cleanup=whitespace"],
            conf=conf,
            ok=(0,),
            input=message.encode("utf-8", "replace"),
        )
        new_head = self._rev(ctx, "HEAD")
        if new_head is None:
            raise WorkspaceError("The commit did not produce a HEAD.")
        return new_head

    @_scoped
    def abort_merge(self, ws: WorkspaceInfo) -> tuple[str, ...] | None:
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        if not self._pending_merge(rec) and not self._unmerged(ctx):
            return None
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        head = self._rev(ctx, "HEAD")
        self._make_conflicted_files_readable(ctx)
        skipped: list[str] = []
        tree = self._worktree_tree(
            rec, ctx, ignore_add_errors=True, skipped=skipped,
        )
        if skipped:
            self._make_conflicted_files_readable(ctx, skipped)
            still_skipped: list[str] = []
            tree = self._worktree_tree(
                rec, ctx, ignore_add_errors=True, skipped=still_skipped,
            )
            tracked = self._tracked_paths(ctx)
            lost = sorted(path for path in still_skipped if path in tracked)
            if lost:
                shown = ", ".join(_quote_relpath(path) for path in lost)
                raise WorkspaceError(
                    f"Could not abort the merge: tracked paths were still left out: {shown}."
                )
        if head is not None:
            self._save_discarded(ctx, common_ctx, ws, tree, head)
        # MERGE_HEAD first: HEAD's files with it would look like a merge that brings nothing.
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE"):
            (rec.git_dir / name).unlink(missing_ok=True)
        self._reset_worktree_to_head(rec, ctx, self._rev_tree(ctx, "HEAD"), clean=not skipped)
        return tuple(skipped) if skipped else None

    @_scoped
    def merge_integration(self, ws: WorkspaceInfo) -> MergeResult:
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        if self._pending_merge(rec):
            self._check_merge_head(rec, ctx)
            return self._conflict(rec, ctx)
        tip = self._rev(common_ctx, f"refs/heads/{self._integration_branch}")
        if tip is None:
            return MergeResult(status="up_to_date")
        head = self._rev(ctx, "HEAD")
        if head is None:
            raise WorkspaceError("The ticket worktree has no commit.")
        if self._is_ancestor(ctx, tip, head):
            return MergeResult(status="up_to_date")
        return self._merge_commit(rec, ctx, common_ctx, ws, head, tip)

    def _merge_commit(
        self, rec: _Record, ctx: _Ctx, common_ctx: _Ctx, ws: WorkspaceInfo, head: str, tip: str,
        *, commit: bool = True, what: str = "the integration branch",
    ) -> MergeResult:
        """What `git merge --no-ff` does, in two parts, because git has one source of attributes for both. The merge
        itself sees none: they can hide a conflict or its markers. The files are written with those of the result,
        which are the ones `git add` reads them with. Without `commit`, a clean merge is left pending too."""
        head_tree = self._rev_tree(ctx, "HEAD")
        notes: list[str] = []
        unmerged = bool(self._unmerged(ctx))            # killed before it wrote MERGE_HEAD
        tree = self._worktree_tree(rec, ctx, ignore_add_errors=True) if unmerged else self.snapshot(ws)
        changed = self._differences(ctx, head_tree, tree)
        if not changed and not unmerged:                # the files are HEAD's, but something else can be staged
            index = self._one(ctx, ["write-tree"])
            changed = self._differences(ctx, head_tree, index)
            tree = index if changed else tree
        if changed or unmerged:
            if changed:
                ref = self._save_discarded(ctx, common_ctx, ws, tree, head)
                notes.append(f"Saved discarded worktree changes as {ref}.")
            self._reset_worktree_to_head(rec, ctx, head_tree)
            tree = self.snapshot(ws)
            changed = self._differences(ctx, head_tree, tree)
            if changed:
                raise WorkspaceError(f"Could not reset the worktree before merging: {_some(changed)}.")
        try:
            merged, stages = self._merge_apart(ctx, common_ctx, head, tip)
            self._check_filter_attributes(ctx, merged)
            staged = self._write_merged(rec, ctx, common_ctx, ws, head, tree, merged, notes)
        except WorkspaceError as exc:
            raise WorkspaceError(" ".join([f"Could not merge {what}: {exc}", *notes])) from exc
        message = f"Merge commit '{tip}' into {ws.branch}\n"
        if commit and not stages:
            sha = self._one(
                ctx, ["commit-tree", staged, "-p", head, "-p", tip, "-F", "-"],
                conf=self._identity_conf(ctx), input=message.encode(),
            )
            self._run(
                ctx, ["update-ref", "-m", f"merge {tip}", "--stdin"],
                input=f"update HEAD {sha} {head}\nupdate ORIG_HEAD {head}\n".encode(),
            )
        else:
            self._set_pending(rec, ctx, head, tip, merged, stages, message)
        detail = " ".join(notes)
        return self._conflict(rec, ctx, detail) if stages else MergeResult(status="merged", detail=detail)

    def _merge_apart(self, ctx: _Ctx, common_ctx: _Ctx, head: str, tip: str) -> tuple[str, list[bytes]]:
        """The merged tree, with the conflict markers in it, and the index entries of the conflicts. In a git dir of
        ours: neither info/attributes nor the merge settings of anybody reach it."""
        own = self._tmp_dir / f"merge-{uuid.uuid4().hex}.git"
        own_ctx = _Ctx(cwd=self._tmp_dir, git_dir=own)
        alone = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1"}
        fmt = self._one(common_ctx, ["rev-parse", "--show-object-format"])
        try:
            self._run(own_ctx, ["init", "-q", "--bare", "--template=", f"--object-format={fmt}"], env_extra=alone)
            (own / "HEAD").write_text(f"{head}\n")      # the name in the markers
            env = {**alone, "GIT_OBJECT_DIRECTORY": str(common_ctx.git_dir / "objects")}
            if (common_ctx.git_dir / "shallow").is_file():
                env["GIT_SHALLOW_FILE"] = str(common_ctx.git_dir / "shallow")
            shared = _line(self._run(common_ctx, ["config", "--get", "core.sharedRepository"], check=False).stdout)
            res = self._run(
                own_ctx, ["merge-tree", "--write-tree", "--no-messages", "-z", "HEAD", tip],
                extra_global=(f"--attr-source={self._empty_tree(ctx)}", "-c", "core.attributesFile=/dev/null"),
                conf=(f"core.sharedRepository={shared}",) if _SHARED.fullmatch(shared) else (),
                env_extra=env, check=False, max_output=_LIST_CAP,
            )
        finally:
            _remove_tree(own)
        merged, *stages = [entry for entry in res.stdout.split(b"\0") if entry] or [b""]
        if res.exit_code not in (0, 1) or not _HEX_OBJECT.fullmatch(_decode(merged)):
            raise WorkspaceError(f"{_short_error(res)}.")
        return _decode(merged), stages

    def _write_merged(
        self, rec: _Record, ctx: _Ctx, common_ctx: _Ctx, ws: WorkspaceInfo, head: str, start: str, merged: str,
        notes: list[str],
    ) -> str:
        """The index and the files, from `start` to the merged tree. `start` is HEAD's tree as git stages it, which
        can have other line endings. read-tree refuses, before it writes anything, a name such as `.git` or `..`, a
        changed file and an untracked one in the way. Returns the merged tree as git stages it: with another one the
        next snapshot would see changes that nobody made."""
        changed = self._run(
            ctx, ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", start, merged],
            max_output=_LIST_CAP,
        ).stdout.split(b"\0")
        entries = b""                   # the changed files as the index has them, without their times
        added: list[str] = []
        attributes = False
        for meta, raw_path in zip(changed[::2], changed[1::2], strict=False):
            _old, mode, _from, sha, status = meta.split(b" ")
            name = _decode(raw_path)
            attributes = attributes or name.rsplit("/", 1)[-1] == ".gitattributes"
            if status != b"D":
                entries += mode + b" " + sha + b"\t" + raw_path + b"\0"
            if status == b"A":
                added.append(name)
        in_the_way = self._ignored_in_the_way(rec, ctx, added)
        if in_the_way:
            ref = self._save_ignored(rec, ctx, common_ctx, ws, head, in_the_way)
            notes.append(
                f"Saved {len(in_the_way)} ignored files or folders that were in the way of the merge as {ref}: "
                f"{_some(in_the_way)}."
            )
        before = (f"--attr-source={start}",)            # the files are still as HEAD's attributes say
        self._run(ctx, ["read-tree", "--reset", start])
        self._run(ctx, ["update-index", "-q", "--refresh"], extra_global=before, check=False)
        res = self._run(ctx, ["read-tree", "-m", "-u", start, merged], extra_global=before, check=False)
        if res.exit_code != 0:
            raise WorkspaceError(f"{_short_error(res)}.")
        if attributes:
            # They can change how every file is written, also those that the merge leaves alone.
            self._checkout_all(ctx, merged)
            entries = b""               # nothing has times now
        # git writes a file as it is when it cannot convert it, and would then stage something else.
        try:
            staged = self._worktree_tree(rec, ctx, read_again=entries)
            wrong = _some(self._differences(ctx, merged, staged)) if staged != merged else ""
        except WorkspaceError as exc:
            wrong = str(exc).rstrip(".")
        if wrong:
            self._reset_worktree_to_head(rec, ctx, self._rev_tree(ctx, "HEAD"))
            raise WorkspaceError(f"with its attributes, git does not read back what it wrote: {wrong}.")
        if staged != merged:
            self._run(ctx, ["read-tree", "--reset", staged])
        return staged

    def _ignored_in_the_way(self, rec: _Record, ctx: _Ctx, added: Sequence[str]) -> list[str]:
        """Ignored files where the merge puts one of its own. Git writes over them without a word."""
        listed = self._run(
            ctx, ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"], max_output=_LIST_CAP,
        )
        ignored = {_decode(entry) for entry in listed.stdout.split(b"\0") if entry}
        new, found = set(added), set()
        for name in ignored:                            # inside a folder that becomes a file
            parts = name.rstrip("/").split("/")
            if any("/".join(parts[:count]) in new for count in range(1, len(parts))):
                found.add(name.rstrip("/"))
        for path in added:
            parts, inside = path.split("/"), False
            for count in range(1, len(parts) + 1):
                part = "/".join(parts[:count])
                inside = inside or f"{part}/" in ignored        # git did not list what is in it
                if not inside and part not in ignored:
                    continue
                try:
                    is_dir = stat.S_ISDIR(os.lstat(rec.path / part).st_mode)
                except OSError:
                    break
                if not is_dir or count == len(parts):
                    found.add(part)
                    break
        return sorted(found)

    def _save_ignored(
        self, rec: _Record, ctx: _Ctx, common_ctx: _Ctx, ws: WorkspaceInfo, head: str, names: Sequence[str],
    ) -> str:
        index = self._tmp_dir / f"index-{uuid.uuid4().hex}"
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            self._run(ctx, ["read-tree", "--empty"], env_extra=env)
            self._run(
                ctx, ["add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul"], env_extra=env,
                extra_global=(f"--attr-source={self._empty_tree(ctx)}",),
                input=b"".join(os.fsencode(name) + b"\0" for name in names),
            )
            return self._save_discarded(ctx, common_ctx, ws, self._one(ctx, ["write-tree"], env_extra=env), head)
        finally:
            index.unlink(missing_ok=True)

    def _set_pending(
        self, rec: _Record, ctx: _Ctx, head: str, tip: str, merged: str, stages: Sequence[bytes], message: str,
    ) -> None:
        """What git leaves in the middle of a merge. MERGE_HEAD goes last: without it the merge is done again."""
        names = list(dict.fromkeys(entry.partition(b"\t")[2] for entry in stages))
        if stages:
            gone = b"0 " + b"0" * len(head) + b"\t"
            self._run(
                ctx, ["update-index", "-z", "--index-info"],
                input=b"".join(entry + b"\0" for entry in (*(gone + name for name in names), *stages)),
            )
            message += "\n# Conflicts:\n" + "".join(f"#\t{_decode(name)}\n" for name in names)
        self._run(
            ctx, ["update-ref", "--no-deref", "--stdin"],
            input=f"update ORIG_HEAD {head}\nupdate AUTO_MERGE {merged}\n".encode(),
        )
        for name, text in (("MERGE_MSG", message), ("MERGE_MODE", "no-ff"), ("MERGE_HEAD", f"{tip}\n")):
            temp = rec.git_dir / f"{name}.new"
            temp.write_bytes(text.encode("utf-8", "surrogateescape"))
            os.replace(temp, rec.git_dir / name)

    def _conflict(self, rec: _Record, ctx: _Ctx, detail: str = "") -> MergeResult:
        marked = self._marked(rec, ctx, self._unmerged(ctx))
        return MergeResult(
            status="conflict", files=tuple(sorted(marked, key=lambda name: (marked[name], name))), detail=detail,
            unmarked=list(marked.values()).count(False),
        )

    def _landing(self, ws: WorkspaceInfo) -> tuple[_Record, _Ctx, str]:
        """The commit a clean ticket worktree would land, with the context of its repository."""
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        if self._pending_merge(rec):
            raise WorkspaceError("Cannot integrate while a merge is in progress.")
        sym = self._run(ctx, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
        if sym.exit_code != 0 or _line(sym.stdout).strip() != ws.branch:
            raise WorkspaceError("The ticket worktree is not on its ticket branch.")
        head = self._rev(ctx, "HEAD")
        if head is None:
            raise WorkspaceError("The ticket worktree has no commit.")
        tree = self.snapshot(ws)
        head_tree = self._rev_tree(ctx, "HEAD")
        if tree != head_tree:
            raise WorkspaceError("Cannot integrate: the worktree is not clean.")
        index_clean = self._run(
            ctx, ["diff-index", "--cached", "--quiet", "HEAD", "--"], check=False,
        )
        if index_clean.exit_code != 0:
            raise WorkspaceError("Cannot integrate: the index is not clean.")
        return rec, _Ctx(cwd=rec.repo, git_dir=rec.common_dir), head

    @_scoped
    def integrate(self, ws: WorkspaceInfo) -> IntegrationResult:
        rec, common_ctx, head = self._landing(ws)
        ref = f"refs/heads/{self._integration_branch}"
        old = self._rev(common_ctx, ref)
        if old is not None and self._is_ancestor(common_ctx, head, old):
            return IntegrationResult(status="integrated", sha=head, detail="", base=rec.landing_base or None)
        if old is not None and not self._is_ancestor(common_ctx, old, head):
            return IntegrationResult(
                status="moved", sha=None,
                detail=f"Integration branch {self._integration_branch} advanced to {old}.",
            )
        checked_out, _ = self._find_checked_out(common_ctx, ref)
        if checked_out is not None:
            path = checked_out.get("worktree", "")
            command = (
                f"git -C {shlex.quote(path)} merge --ff-only {shlex.quote(ws.branch)}"
            )
            return IntegrationResult(
                status="blocked", sha=None,
                detail=(
                    f"Integration branch {self._integration_branch} is checked out at {path}; "
                    f"run: {command}"
                ),
            )
        old_value = old if old is not None else "0" * len(head)
        base = old or rec.base_sha
        self._save_record(replace(rec, landing_base=base))      # a crash after the update cannot tell it any more
        res = self._update_ref(common_ctx, ref, head, old_value)
        if res.exit_code == 0:
            return IntegrationResult(status="integrated", sha=head, detail="", base=base)
        now = self._rev(common_ctx, ref)
        if now != old:
            return IntegrationResult(
                status="moved", sha=None,
                detail=f"Integration branch {self._integration_branch} advanced to {now}.",
            )
        raise WorkspaceError(f"Could not update the integration branch: {_short_error(res)}.")

    def _find_checked_out(
        self, ctx: _Ctx, ref: str,
    ) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
        entries = self._parse_worktrees(ctx)
        for entry in entries:
            if entry.get("branch") == ref:
                return entry, entries
        return None, entries

    @_scoped
    def is_integrated(self, ws: WorkspaceInfo, sha: str) -> bool:
        if not _HEX_SHA.fullmatch(sha):
            return False
        rec = self._record(ws)
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        ref = f"refs/heads/{self._integration_branch}"
        if self._rev(common_ctx, ref) is None:
            return False
        res = self._run(
            common_ctx, ["merge-base", "--is-ancestor", sha, ref], check=False,
        )
        if res.timed_out:
            raise WorkspaceError("Checking whether the commit is integrated timed out.")
        return res.exit_code == 0

    @_scoped
    def cleanup(self, ws: WorkspaceInfo, sha: str) -> None:
        if not self.is_integrated(ws, sha):
            raise WorkspaceError("Refusing cleanup: the commit is not integrated.")
        rec = self._record(ws)
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        ref = f"refs/heads/{ws.branch}"
        tip = self._rev(common_ctx, ref)
        if tip is not None and tip != sha:
            raise WorkspaceError(
                "Refusing cleanup: the ticket branch holds commits after the integrated commit."
            )
        self._remove(rec, ws, tip)

    @_scoped
    def drop_unchanged(self, ws: WorkspaceInfo) -> None:
        """Remove the worktree and branch of a ticket that changed nothing. Refuses if it did."""
        rec = self._assert_safe(ws)
        ctx = _Ctx(cwd=rec.path, git_dir=rec.git_dir, work_tree=rec.path)
        head = self._rev(ctx, "HEAD")
        if head != rec.base_sha or self.snapshot(ws) != self._rev_tree(ctx, "HEAD"):
            raise WorkspaceError("Refusing to remove a worktree that has changes.")
        self._remove(rec, ws, head)

    def _remove(self, rec: _Record, ws: WorkspaceInfo, tip: str | None) -> None:
        common_ctx = _Ctx(cwd=rec.repo, git_dir=rec.common_dir)
        ref = f"refs/heads/{ws.branch}"
        entry, _ = self._find_worktree(common_ctx, rec.path)
        if entry is not None:
            if rec.path.exists() or rec.path.is_symlink():
                if not rec.path.is_dir():
                    raise WorkspaceError("Refusing cleanup: the worktree path is not a directory.")
                self._assert_safe(ws)
                res = self._run(
                    common_ctx, ["worktree", "remove", "--force", str(rec.path)], check=False,
                )
                if res.exit_code != 0:
                    if rec.path.exists():
                        raise WorkspaceError(f"Could not remove the worktree: {_short_error(res)}.")
            else:
                self._run(common_ctx, ["worktree", "prune", "--expire", "now"])
                remaining, _ = self._find_worktree(common_ctx, rec.path)
                if remaining is not None:
                    raise WorkspaceError("Could not clear the stale worktree registration.")
        elif rec.path.exists() or rec.path.is_symlink():
            raise WorkspaceError("Refusing cleanup: the directory is not a registered worktree.")
        if tip is not None:
            res = self._run(common_ctx, ["branch", "-D", ws.branch], check=False)
            if res.exit_code != 0 and self._rev(common_ctx, ref) is not None:
                raise WorkspaceError(f"Could not delete the ticket branch: {_short_error(res)}.")
