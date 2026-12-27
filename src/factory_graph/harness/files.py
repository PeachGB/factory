"""Path-confined file access inside one root directory, walked by directory fd."""
from __future__ import annotations

import codecs
import errno
import json
import os
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, NoReturn

from .. import proc

MAX_READ_BYTES = 256 * 1024
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_EDIT_BYTES = 8 * 1024 * 1024
MAX_LINE_CHARS = 1000
MAX_MATCH_TEXT_CHARS = 200
MAX_SEARCH_RESULTS = 500
MAX_SCAN_BYTES = 16 * 1024 * 1024
DEFAULT_SEARCH_TIMEOUT_S = 10.0

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_LEAF_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

_SEARCH_SCRIPT = f"""
import json, re, sys
pattern, max_results = sys.argv[1], max(1, int(sys.argv[2]))
records = json.loads(sys.stdin.read() or "[]")
try:
    rx = re.compile(pattern)
except re.error as exc:
    print(json.dumps({{"error": "invalid regex: " + str(exc)}}))
    raise SystemExit(0)
matches = []
truncated = False
for rec in records:
    for number, line in enumerate(rec["text"].splitlines(), 1):
        if rx.search(line[:{MAX_LINE_CHARS}]):
            if len(matches) >= max_results:
                truncated = True
                break
            matches.append({{"path": rec["path"], "line": number,
                            "text": line[:{MAX_MATCH_TEXT_CHARS}]}})
    if truncated:
        break
print(json.dumps({{"matches": matches, "truncated": truncated}}))
"""


class FileError(Exception):
    """A file operation was refused by the confinement rules."""


@dataclass(frozen=True)
class ReadResult:
    text: str | None
    size: int
    offset: int
    binary: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class DirEntry:
    name: str
    kind: str
    size: int = 0


@dataclass(frozen=True)
class SearchMatch:
    path: str
    line: int
    text: str


@dataclass(frozen=True)
class SearchResult:
    matches: tuple[SearchMatch, ...] = ()
    truncated: bool = False
    error: str | None = None


class _SearchTimeout(Exception):
    pass


def _raise_os(err: OSError, name: str, parent_fd: int | None = None) -> NoReturn:
    if err.errno in (errno.ELOOP, errno.ENOTDIR) and parent_fd is not None:
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            pass
        else:
            if stat.S_ISLNK(st.st_mode):
                raise FileError(f"symlink not followed: {name}") from err
    if err.errno == errno.ELOOP:
        raise FileError(f"symlink not followed: {name}") from err
    if err.errno == errno.ENOENT:
        raise FileError(f"no such file or directory: {name}") from err
    if err.errno == errno.ENOTDIR:
        raise FileError(f"not a directory: {name}") from err
    if err.errno in (errno.EACCES, errno.EPERM):
        raise FileError(f"permission denied: {name}") from err
    raise FileError(f"{name}: {err.strerror}") from err


def _decode_text(data: bytes, *, complete: bool) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if not complete:
            try:
                decoder = codecs.getincrementaldecoder("utf-8")()
                return decoder.decode(data, final=False)
            except UnicodeDecodeError:
                return None
        return None


def _pread_all(fd: int, offset: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    position = offset
    while remaining > 0:
        try:
            chunk = os.pread(fd, min(65536, remaining), position)
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            raise
        if not chunk:
            break
        chunks.append(chunk)
        position += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class Root:
    """A directory opened once; every path is resolved from that directory fd."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._root_path = os.path.realpath(os.fspath(path))
        self._root_fd: int | None = os.open(self._root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

    @property
    def path(self) -> str:
        return self._root_path

    def close(self) -> None:
        fd = self._root_fd
        self._root_fd = None
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> Root:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _borrow_root(self) -> int:
        if self._root_fd is None:
            raise FileError("root is closed")
        return self._root_fd

    def _parts(self, path: str | os.PathLike[str]) -> list[str]:
        if isinstance(path, os.PathLike):
            path = os.fspath(path)
        if not isinstance(path, str):
            raise FileError("path must be a string")
        if "\x00" in path:
            raise FileError("NUL byte in path")
        root = self._root_path
        if path.startswith("/"):
            if root == "/":
                rel = path.lstrip("/")
            elif path == root:
                rel = ""
            elif path.startswith(root + "/"):
                rel = path[len(root) + 1:]
            else:
                raise FileError(f"absolute path outside root: {path}")
        else:
            rel = path
        parts: list[str] = []
        for comp in rel.split("/"):
            if comp in ("", "."):
                continue
            if comp == "..":
                raise FileError("'..' component not allowed")
            if comp.lower() == ".git":
                raise FileError("'.git' component not allowed")
            parts.append(comp)
        return parts

    def _file_parts(self, path: str | os.PathLike[str]) -> list[str]:
        parts = self._parts(path)
        if not parts:
            raise FileError("path must name a file inside the root")
        return parts

    @contextmanager
    def _open_dir(self, parts: list[str], *, create: bool = False) -> Iterator[int]:
        fd = os.dup(self._borrow_root())
        try:
            for comp in parts:
                try:
                    new_fd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError as exc:
                    if not create:
                        _raise_os(exc, comp, fd)
                    try:
                        os.mkdir(comp, 0o777, dir_fd=fd)
                    except FileExistsError:
                        pass
                    except OSError as mkdir_exc:
                        _raise_os(mkdir_exc, comp, fd)
                    try:
                        new_fd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
                    except OSError as open_exc:
                        _raise_os(open_exc, comp, fd)
                except OSError as exc:
                    _raise_os(exc, comp, fd)
                os.close(fd)
                fd = new_fd
            yield fd
        finally:
            if fd >= 0:
                os.close(fd)

    def _open_leaf(self, parent_fd: int, name: str, flags: int) -> int:
        try:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent_fd)
        except OSError as exc:
            _raise_os(exc, name, parent_fd)

    def _regular_fd(self, parent_fd: int, name: str, *, single_link: bool) -> tuple[int, os.stat_result]:
        fd = self._open_leaf(parent_fd, name, os.O_RDONLY)
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise FileError(f"not a regular file: {name}")
        if single_link and st.st_nlink != 1:
            os.close(fd)
            raise FileError(f"refusing to write hard-linked file: {name}")
        return fd, st

    def read_file(
        self, path: str | os.PathLike[str], *, offset: int = 0, limit: int = MAX_READ_BYTES,
    ) -> ReadResult:
        parts = self._file_parts(path)
        if offset < 0 or limit < 0:
            raise FileError("offset and limit must not be negative")
        limit = min(limit, MAX_READ_BYTES)
        with self._open_dir(parts[:-1]) as parent:
            fd, st = self._regular_fd(parent, parts[-1], single_link=False)
            try:
                data = _pread_all(fd, offset, limit)
            except OSError as exc:
                _raise_os(exc, parts[-1], parent)
            finally:
                os.close(fd)
        size = st.st_size
        end = offset + len(data)
        truncated = end < size
        text = _decode_text(data, complete=not truncated)
        return ReadResult(
            text=text, size=size, offset=offset, binary=text is None, truncated=truncated,
        )

    def _atomic_write(self, parent_fd: int, name: str, data: bytes, mode: int) -> None:
        tmp_name: str | None = None
        fd: int | None = None
        for _ in range(20):
            candidate = f".factory-graph-tmp-{os.urandom(8).hex()}"
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=parent_fd,
                )
            except FileExistsError:
                continue
            tmp_name = candidate
            break
        if tmp_name is None or fd is None:
            raise FileError("cannot create temporary file")
        try:
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fchmod(fd, mode)
            except OSError as exc:
                _raise_os(exc, name, parent_fd)
            finally:
                os.close(fd)
            try:
                os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError as exc:
                _raise_os(exc, name, parent_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                except OSError:
                    pass

    def _writable_target(self, parent_fd: int, name: str) -> int:
        try:
            fd = self._open_leaf(parent_fd, name, os.O_RDONLY)
        except FileError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return 0o644
            raise
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileError(f"not a regular file: {name}")
        if st.st_nlink != 1:
            raise FileError(f"refusing to write hard-linked file: {name}")
        return stat.S_IMODE(st.st_mode)

    def write_file(self, path: str | os.PathLike[str], data: str | bytes) -> None:
        parts = self._file_parts(path)
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        with self._open_dir(parts[:-1], create=True) as parent:
            mode = self._writable_target(parent, parts[-1])
            self._atomic_write(parent, parts[-1], payload, mode)

    def edit_file(
        self, path: str | os.PathLike[str], old: str, new: str,
    ) -> None:
        if not isinstance(old, str) or not isinstance(new, str):
            raise FileError("old and new must be strings")
        if not old:
            raise FileError("old text must not be empty")
        parts = self._file_parts(path)
        with self._open_dir(parts[:-1]) as parent:
            fd, st = self._regular_fd(parent, parts[-1], single_link=True)
            try:
                if st.st_size > MAX_EDIT_BYTES:
                    raise FileError(f"file too large to edit: {parts[-1]}")
                raw = _pread_all(fd, 0, st.st_size)
            finally:
                os.close(fd)
            text = _decode_text(raw, complete=True)
            if text is None:
                raise FileError(f"binary file: {parts[-1]}")
            count = text.count(old)
            if count == 0:
                raise FileError("old text not found")
            if count > 1:
                raise FileError(f"old text is not unique ({count} matches)")
            updated = text.replace(old, new, 1).encode("utf-8")
            self._atomic_write(parent, parts[-1], updated, stat.S_IMODE(st.st_mode))

    def delete_file(self, path: str | os.PathLike[str]) -> None:
        parts = self._file_parts(path)
        with self._open_dir(parts[:-1]) as parent:
            fd, _st = self._regular_fd(parent, parts[-1], single_link=False)
            os.close(fd)
            try:
                os.unlink(parts[-1], dir_fd=parent)
            except OSError as exc:
                _raise_os(exc, parts[-1], parent)

    def list_dir(self, path: str | os.PathLike[str] = ".") -> list[DirEntry]:
        parts = self._parts(path)
        with self._open_dir(parts) as fd:
            try:
                names = sorted(os.listdir(fd))
            except OSError as exc:
                _raise_os(exc, "/".join(parts) or ".")
            result: list[DirEntry] = []
            for name in names:
                if name.lower() == ".git":
                    continue
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    kind = "symlink"
                elif stat.S_ISDIR(st.st_mode):
                    kind = "dir"
                elif stat.S_ISREG(st.st_mode):
                    kind = "file"
                else:
                    kind = "other"
                result.append(
                    DirEntry(name=name, kind=kind, size=st.st_size if kind == "file" else 0)
                )
            return result

    def _walk_search(
        self,
        dir_fd: int,
        prefix: str,
        records: list[dict[str, str]],
        deadline: float,
        state: dict[str, int],
    ) -> None:
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError:
            return
        for name in names:
            if time.monotonic() > deadline:
                raise _SearchTimeout()
            if name.lower() == ".git":
                continue
            child = f"{prefix}/{name}" if prefix else name
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    child_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
                except OSError:
                    continue
                try:
                    self._walk_search(child_fd, child, records, deadline, state)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode):
                self._search_file(dir_fd, name, child, st, records, deadline, state)

    def _search_file(
        self,
        dir_fd: int,
        name: str,
        rel_path: str,
        st: os.stat_result,
        records: list[dict[str, str]],
        deadline: float,
        state: dict[str, int],
    ) -> None:
        if st.st_size > MAX_SEARCH_FILE_BYTES:
            return
        if state["truncated"] or state["bytes"] + st.st_size > MAX_SCAN_BYTES:
            state["truncated"] = 1
            return
        try:
            fd = os.open(name, _LEAF_FLAGS, dir_fd=dir_fd)
        except OSError:
            return
        try:
            fresh = os.fstat(fd)
            if not stat.S_ISREG(fresh.st_mode) or fresh.st_size > MAX_SEARCH_FILE_BYTES:
                return
            data = _pread_all(fd, 0, fresh.st_size)
        except OSError:
            return
        finally:
            os.close(fd)
        if time.monotonic() > deadline:
            raise _SearchTimeout()
        state["bytes"] += len(data)
        text = _decode_text(data, complete=True)
        if text is None:
            return
        records.append({"path": rel_path, "text": text})

    def _regex_search(
        self, pattern: str, records: list[dict[str, str]], max_results: int,
        timeout_s: float, truncated: bool,
    ) -> SearchResult:
        payload = json.dumps(records).encode("utf-8")
        res = proc.run(
            [sys.executable, "-I", "-S", "-c", _SEARCH_SCRIPT, pattern, str(max_results)],
            env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
            timeout_s=timeout_s,
            max_output=1_000_000,
            stdin=payload,
        )
        if res.timed_out:
            return SearchResult(
                truncated=truncated,
                error=f"search timed out after {timeout_s:.1f}s (regex may be pathological)",
            )
        if res.exit_code != 0:
            detail = res.stdout.decode("utf-8", errors="replace")[-500:]
            return SearchResult(
                truncated=truncated,
                error=f"search subprocess failed (exit {res.exit_code}): {detail}",
            )
        try:
            parsed = json.loads(res.stdout.decode("utf-8", errors="replace") or "{}")
        except ValueError as exc:
            return SearchResult(truncated=truncated, error=f"invalid search output: {exc}")
        if parsed.get("error"):
            return SearchResult(truncated=truncated, error=str(parsed["error"]))
        matches = tuple(
            SearchMatch(path=str(item["path"]), line=int(item["line"]), text=str(item["text"]))
            for item in parsed.get("matches", [])
        )
        return SearchResult(
            matches=matches,
            truncated=bool(truncated or parsed.get("truncated")),
            error=None,
        )

    def search(
        self,
        pattern: str,
        path: str | os.PathLike[str] = ".",
        *,
        max_results: int = 100,
        timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S,
    ) -> SearchResult:
        if not isinstance(pattern, str):
            return SearchResult(error="pattern must be a string")
        if "\x00" in pattern:
            return SearchResult(error="pattern contains a NUL byte")
        if timeout_s <= 0:
            return SearchResult(error="search timed out (timeout must be positive)")
        max_results = max(1, min(int(max_results), MAX_SEARCH_RESULTS))
        try:
            parts = self._parts(path)
        except FileError as exc:
            return SearchResult(error=str(exc))
        deadline = time.monotonic() + timeout_s
        records: list[dict[str, str]] = []
        state = {"bytes": 0, "truncated": 0}
        try:
            if not parts:
                fd = os.dup(self._borrow_root())
                try:
                    self._walk_search(fd, "", records, deadline, state)
                finally:
                    os.close(fd)
            else:
                with self._open_dir(parts[:-1]) as parent:
                    fd = self._open_leaf(parent, parts[-1], os.O_RDONLY)
                    try:
                        st = os.fstat(fd)
                        full = "/".join(parts)
                        if stat.S_ISDIR(st.st_mode):
                            self._walk_search(fd, full, records, deadline, state)
                        elif stat.S_ISREG(st.st_mode):
                            self._search_file(
                                parent, parts[-1], full, st, records, deadline, state,
                            )
                        else:
                            raise FileError(f"not a regular file or directory: {parts[-1]}")
                    finally:
                        os.close(fd)
        except _SearchTimeout:
            return SearchResult(
                truncated=bool(state["truncated"]),
                error=f"search timed out after {timeout_s:.1f}s while scanning",
            )
        except FileError as exc:
            return SearchResult(error=str(exc))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return SearchResult(
                truncated=bool(state["truncated"]),
                error=f"search timed out after {timeout_s:.1f}s while scanning",
            )
        return self._regex_search(
            pattern, records, max_results, remaining, bool(state["truncated"]),
        )
