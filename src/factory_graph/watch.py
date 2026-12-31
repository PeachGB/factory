"""Looks at an agent that seems stuck while it is still working.

An agent that waits for a command cannot notice that the command is going nowhere. Plain rules decide when to
look; then an agent that only reads chooses between waiting, ending the command, and stopping the run so that the
user is asked. It changes nothing itself, and the fixed time limits hold whether it answers or not.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Sequence

from . import proc
from .contracts import Advice, CommandResult, RoleRequest
from .rescue import NO_NETWORK

logger = logging.getLogger(__name__)

EVERY_S = 5.0
# Without network, errors that keep coming for this long are retries that cannot work. One error is not enough:
# the command may have gone on to something else.
OFFLINE_FOR_S = 45.0
MAX_LOOKS = 2                   # for one run of a role, and one for each cause
ADVICE_TIMEOUT_S = 240
ADVICE_TURNS = 6
MAX_OUTPUT_CHARS = 6_000
MAX_COMMAND_CHARS = 4_000
MAX_TASK_CHARS = 8_000

Tap = Callable[[bytes], None]


class _Output:
    """The end of what a running command prints, and since when it complains about the network."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._text = ""
        self._searched = float("-inf")
        self._first: float | None = None
        self._last = 0.0

    def add(self, chunk: bytes) -> None:
        now = self._clock()
        text = chunk.decode("utf-8", "replace")
        with self._lock:
            self._text = (self._text + text)[-2 * MAX_OUTPUT_CHARS:]
            if now - self._searched < 1.0:          # a command may print a lot
                return
            self._searched = now
            if NO_NETWORK.search(text):
                self._first = now if self._first is None else self._first
                self._last = now

    def offline(self) -> bool:
        with self._lock:
            return self._first is not None and self._last - self._first >= OFFLINE_FOR_S

    def tail(self, redact: Callable[[str], str]) -> str:
        with self._lock:
            text = self._text
        if len(text) == 2 * MAX_OUTPUT_CHARS:
            text = text.partition("\n")[2]          # half a line could hold half a key, which nothing would hide
        return redact(text)[-MAX_OUTPUT_CHARS:]


class Watch:
    """`ask(request, session, task)` runs the agent; `drop(session)` is told when nobody waits for it any more."""

    def __init__(
        self, *, after_s: float, ask: Callable[[RoleRequest, str, str], Advice | None],
        drop: Callable[[str], None], offline: Callable[[RoleRequest], bool],
        changes: Callable[[RoleRequest], str], redact: Callable[[str], str],
        clock: Callable[[], float] = time.monotonic, every_s: float = EVERY_S,
    ) -> None:
        self.after_s = after_s
        self._ask, self._drop, self._offline, self._changes = ask, drop, offline, changes
        self._redact = redact
        self._clock = clock
        self._every_s = every_s
        self._lock = threading.Lock()
        self._causes: dict[str, set[str]] = {}

    def _take(self, request: RoleRequest, cause: str) -> bool:
        with self._lock:
            causes = self._causes.setdefault(request.session_id.partition(".h")[0], set())
            if self.after_s <= 0 or cause in causes or len(causes) >= MAX_LOOKS:
                return False
            causes.add(cause)
            return True

    @staticmethod
    def _session(request: RoleRequest) -> str:
        # Never the same twice: a finished session would answer with what it said about something else.
        return f"{request.session_id.partition('.h')[0]}-look-{uuid.uuid4().hex[:8]}"

    def command(
        self, request: RoleRequest, command: str, recent: Sequence[str], run: Callable[[Tap | None], CommandResult],
    ) -> tuple[CommandResult, Advice | None]:
        """Run the command in this thread. With an advice, the command was ended before its time."""
        if self.after_s <= 0:
            return run(None), None
        output = _Output(self._clock)
        finished = threading.Event()
        ending = threading.Lock()
        found: list[Advice] = []
        session = self._session(request)
        asked, waiting = threading.Event(), threading.Event()
        me = threading.current_thread()

        def end(advice: Advice) -> None:
            with ending:                    # this thread may already be running the next command
                if not finished.is_set():
                    found.append(advice)
                    proc.kill_running(me)

        def look() -> None:
            started = self._clock()
            offline = self._offline(request)
            while not finished.wait(self._every_s):
                if offline and output.offline() and self._take(request, "network"):
                    return end(Advice(
                        decision="cut",
                        summary="It kept trying to reach the network, and commands here have no network.",
                        guidance="Do not install or download anything. Go on with what does not need it, and say in "
                                 "your report which checks could not run and why.",
                    ))
                elapsed = self._clock() - started
                if asked.is_set() or elapsed < self.after_s:
                    continue
                if not self._take(request, " ".join(command.split())):
                    continue
                asked.set()
                with ending:                # the workspace serves one thread: the agent waits for this
                    if finished.is_set():
                        return
                    question = self._command_task(
                        request, command, recent, output.tail(self._redact), elapsed, offline,
                    )
                waiting.set()
                try:
                    advice = self._ask(request, session, question)
                finally:
                    waiting.clear()
                if advice is not None and advice.decision != "wait":
                    return end(advice)

        def guarded() -> None:
            try:
                look()
            except Exception:
                logger.exception("watch: could not look at a command")

        watcher = threading.Thread(target=guarded, daemon=True, name="watch")
        watcher.start()
        try:
            result = run(output.add)
        finally:
            with ending:
                finished.set()
            if waiting.is_set():
                # It is left to end alone. Killed at the wrong moment it would look like a provider that is down.
                self._drop(session)
        return result, found[0] if found and result.exit_code != 0 else None

    def idle(self, request: RoleRequest, done: str) -> Advice | None:
        """For an agent that may write, filled its context and has not changed anything."""
        if not self._take(request, "idle"):
            return None
        try:
            return self._ask(request, self._session(request), self._redact("\n\n".join((
                "An agent that has to write code used up its whole context reading and has not changed any file. It "
                "now starts again with a summary. `cut` has no meaning here: use `wait` with `guidance` to tell it "
                "where to begin, or `ask` when a person has to decide something first.",
                f"Its task:\n{request.task[:MAX_TASK_CHARS]}",
                f"What it did:\n{done}",
            ))))
        except Exception:
            logger.exception("watch: could not look at an idle run")
            return None

    def _command_task(
        self, request: RoleRequest, command: str, recent: Sequence[str], output: str, elapsed: float, offline: bool,
    ) -> str:
        return self._redact("\n\n".join((
            f"A command of a running agent has taken {int(elapsed)} s and has not ended.",
            f"Network for its commands: {'no' if offline else 'yes'}",
            f"The command:\n{command[:MAX_COMMAND_CHARS]}",
            f"The end of what it printed so far:\n{output or '(nothing)'}",
            "What the agent did before, oldest first:\n" + ("\n".join(f"- {note}" for note in recent) or "(nothing)"),
            f"What it had changed before this command:\n{self._changes(request) or '(nothing recorded)'}",
            f"The agent's task:\n{request.task[:MAX_TASK_CHARS]}",
        )))
