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


# The command each thread is waiting for, so another thread can end it (kill_running).
_running: dict[threading.Thread, subprocess.Popen] = {}


class StopRun(Exception):
    """Raised by an on_stdout_line callback to kill the process group and stop run()."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = str(reason)


class _Capture(threading.Thread):
    """Drain a pipe to the end, keeping only the first and last half of `limit` bytes."""

    def __init__(
        self, stream, limit: int, on_line: Callable[[bytes], None] | None = None,
        max_line: int | None = None, on_overflow: Callable[[], None] | None = None,
        on_bytes: Callable[[bytes], None] | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self._stream, self._half = stream, max(limit // 2, 1)
        self._head, self._tail, self.truncated = bytearray(), bytearray(), False
        self._on_line = on_line
        self._on_bytes = on_bytes
        self._max_line = max_line
        self._on_overflow = on_overflow
        self._linebuf = bytearray()
        self._skipping = False
        self.start()

    def run(self) -> None:
        try:
            while chunk := self._stream.read1(65536):
                if self._on_bytes is not None:
                    self._on_bytes(chunk)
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
            if self._on_line is not None and not self._skipping and self._linebuf:
                if self._max_line is not None and len(self._linebuf) > self._max_line:
                    if self._on_overflow is not None:
                        self._on_overflow()
                else:
                    line = bytes(self._linebuf)
                    self._linebuf.clear()
                    self._emit(line)

    def _feed_lines(self, chunk: bytes) -> None:
        self._linebuf.extend(chunk)
        start = 0
        while True:
            if self._skipping:
                index = self._linebuf.find(b"\n", start)
                if index < 0:
                    self._linebuf.clear()
                    return
                start = index + 1
                self._skipping = False
                continue
            index = self._linebuf.find(b"\n", start)
            if index < 0:
                remaining = len(self._linebuf) - start
                if self._max_line is not None and remaining > self._max_line:
                    self._linebuf.clear()
                    self._skipping = True
                    if self._on_overflow is not None:
                        self._on_overflow()
                elif start:
                    del self._linebuf[:start]
                return
            line = bytes(self._linebuf[start:index])
            start = index + 1
            if self._max_line is not None and len(line) > self._max_line:
                if self._on_overflow is not None:
                    self._on_overflow()
                continue
            self._emit(line)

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
    max_line: int | None = None,
    on_stdout: Callable[[bytes], None] | None = None,
) -> ProcResult:
    """OSError only when our own interpreter cannot start; a missing program is exit code 127. `on_stdout` gets
    all the output, in pieces, also what is over `max_output`."""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _LAUNCHER, str(os.getpid()), *argv],
        cwd=cwd, env=dict(env), start_new_session=True,
        stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
    )
    _running[threading.current_thread()] = proc
    stop_reason: str | None = None

    def stop(reason: str) -> None:
        nonlocal stop_reason
        if stop_reason is not None:
            return
        stop_reason = reason
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def handle_line(line: bytes) -> None:
        if stop_reason is not None or on_stdout_line is None:
            return
        try:
            on_stdout_line(line)
        except StopRun as exc:
            stop(exc.reason or "stopped")
        except Exception as exc:
            message = str(exc).strip()
            detail = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
            stop(f"stdout callback failed: {detail}")

    def handle_overflow() -> None:
        if stop_reason is None:
            stop(f"stdout line exceeded {max_line} bytes")

    out = _Capture(
        proc.stdout, max_output,
        handle_line if on_stdout_line is not None else None,
        max_line=max_line if on_stdout_line is not None else None,
        on_overflow=handle_overflow if on_stdout_line is not None else None, on_bytes=on_stdout,
    )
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
        _running.pop(threading.current_thread(), None)
        _kill_group(proc)
    for capture in filter(None, (out, err)):
        capture.join(5)
    return ProcResult(
        exit_code=None if timed_out or stop_reason is not None else proc.returncode,
        stdout=out.value(), stderr=err.value() if err else b"", timed_out=timed_out,
        truncated=out.truncated or bool(err and err.truncated), stop_reason=stop_reason,
    )


def kill_running(thread: threading.Thread) -> None:
    """End the command that run() is waiting for in that thread, if there is one. It returns there as a
    command killed by a signal."""
    proc = _running.get(thread)
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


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
