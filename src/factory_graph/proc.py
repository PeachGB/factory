"""Run one program from an argv: never a shell, never inherited environment or stdin."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

# exec'd first so the child dies with us even on SIGKILL. A preexec_fn would do the same,
# but running Python between fork and exec is unsafe in a threaded process.
_LAUNCHER = (
    "import ctypes,os,signal,sys\n"
    "ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0)\n"
    "if os.getppid() != int(sys.argv[1]): os._exit(125)\n"
    "try: os.execvpe(sys.argv[2], sys.argv[2:], os.environ)\n"
    "except OSError as e: sys.stderr.write(f'cannot run {sys.argv[2]}: {e.strerror}\\n'); os._exit(127)\n"
)


def host_path(path: str | None) -> str:
    """PATH for a host child: only absolute, non-empty entries, in order.

    A relative entry such as ``.`` or ``node_modules/.bin`` would resolve inside
    the (model-written) working directory. ``None`` means the current PATH.
    """
    raw = os.environ.get("PATH", "") if path is None else path
    return os.pathsep.join(
        entry for entry in raw.split(os.pathsep) if entry and os.path.isabs(entry)
    )


@dataclass(frozen=True)
class ProcResult:
    exit_code: int | None       # None when it was killed on timeout or stopped
    stdout: bytes
    stderr: bytes               # empty when merged into stdout
    timed_out: bool
    truncated: bool
    stop_reason: str | None = None


class StopRun(Exception):
    """Raised by an on_stdout_line callback to kill the process group and stop run()."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = str(reason)


class _Capture(threading.Thread):
    """Drain a pipe to the end, keeping only the first and last half of `limit` bytes."""

    def __init__(self, stream, limit: int, on_line: Callable[[bytes], None] | None = None) -> None:
        super().__init__(daemon=True)
        self._stream, self._half = stream, max(limit // 2, 1)
        self._head, self._tail, self.truncated = bytearray(), bytearray(), False
        self._on_line = on_line
        self._linebuf = bytearray()
        self.start()

    def run(self) -> None:
        try:
            while chunk := self._stream.read1(65536):
                room = self._half - len(self._head)
                self._head += chunk[:max(room, 0)]
                self._tail += chunk[max(room, 0):]
                if len(self._tail) > self._half:
                    del self._tail[:-self._half]
                    self.truncated = True
                if self._on_line is not None:
                    self._feed_lines(chunk)
        except (OSError, ValueError):
            pass
        finally:
            if self._on_line is not None and self._linebuf:
                line = bytes(self._linebuf)
                self._linebuf.clear()
                self._emit(line)

    def _feed_lines(self, chunk: bytes) -> None:
        self._linebuf.extend(chunk)
        start = 0
        while True:
            index = self._linebuf.find(b"\n", start)
            if index < 0:
                break
            line = bytes(self._linebuf[start:index])
            start = index + 1
            self._emit(line)
        if start:
            del self._linebuf[:start]

    def _emit(self, line: bytes) -> None:
        if line.endswith(b"\r"):
            line = line[:-1]
        self._on_line(line)

    def value(self) -> bytes:
        gap = b"\n[... output truncated ...]\n" if self.truncated else b""
        return bytes(self._head) + gap + bytes(self._tail)


def run(
    argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | str | None = None, timeout_s: float,
    max_output: int = 1_000_000, merge_stderr: bool = False, stdin: bytes | None = None,
    on_stdout_line: Callable[[bytes], None] | None = None,
) -> ProcResult:
    """OSError only when our own interpreter cannot start; a missing program is exit code 127."""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _LAUNCHER, str(os.getpid()), *argv],
        cwd=cwd, env=dict(env), start_new_session=True,
        stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
    )
    stop_reason: str | None = None

    def handle_line(line: bytes) -> None:
        nonlocal stop_reason
        if stop_reason is not None or on_stdout_line is None:
            return
        try:
            on_stdout_line(line)
        except StopRun as exc:
            stop_reason = exc.reason or "stopped"
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    out = _Capture(proc.stdout, max_output, handle_line if on_stdout_line is not None else None)
    err = None if merge_stderr else _Capture(proc.stderr, max_output)
    if stdin is not None:
        threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
    timed_out = False
    deadline = time.monotonic() + timeout_s
    try:
        proc.wait(timeout=timeout_s)
        # A background grandchild may still hold the pipes; give it only the time that is left.
        for capture in filter(None, (out, err)):
            capture.join(max(0.0, min(deadline - time.monotonic(), 2.0)))
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _kill_group(proc)
    for capture in filter(None, (out, err)):
        capture.join(5)
    return ProcResult(
        exit_code=None if timed_out or stop_reason is not None else proc.returncode,
        stdout=out.value(), stderr=err.value() if err else b"", timed_out=timed_out,
        truncated=out.truncated or bool(err and err.truncated), stop_reason=stop_reason,
    )


def _feed(pipe, data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.close()
    except OSError:
        pass


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()
