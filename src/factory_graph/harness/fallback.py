"""Try a role's models in order, handing over only when a provider is at LIMIT."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..contracts import (
    Access,
    Capabilities,
    Harness,
    ModelRef,
    Progress,
    RoleRequest,
    RoleResult,
    Status,
)
from .errors import MAX_ERROR_CHARS, cap_text, scrub_host_paths

Chain = Sequence[tuple[ModelRef, Harness]]
SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")


class _Cooldown(float):
    """The cooldown end time, with why the provider is down beside it."""

    reason: str
    permanent: bool

    def __new__(cls, until: float, reason: str, permanent: bool) -> "_Cooldown":
        value = super().__new__(cls, until)
        value.reason = reason
        value.permanent = bool(permanent)
        return value


def _redact_value(value: Any, redact: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            (redact(key) if isinstance(key, str) else key): _redact_value(item, redact)
            for key, item in value.items()
        }
    return value


def _takeover_task(
    original_task: str,
    previous: ModelRef,
    next_ref: ModelRef,
    why: str,
    last_text: str,
) -> str:
    last = last_text if last_text else "(no text yet)"
    return (
        f"{original_task}\n\n"
        f"Handover from {previous} to {next_ref}: {previous} is unavailable ({why}).\n"
        f"The previous attempt's last text:\n{last}\n\n"
        "the worktree may hold partial work; check git_diff"
    )


class FallbackHarness:
    name = "fallback"

    def __init__(
        self,
        chain: Chain,
        max_handovers: int,
        cooldown: float,
        records_dir: Path | str | None = None,
        redact: Callable[[str], str] | None = None,
        down_until: dict[str, float] | None = None,
        *,
        clock: Callable[[], float] | None = None,
        progress: Callable[[Progress], None] | None = None,
    ) -> None:
        self.chain = list(chain)
        self.max_handovers = max(0, int(max_handovers))
        self.cooldown = float(cooldown)
        self.records_dir = Path(records_dir) if records_dir is not None else None
        self.redact = redact or (lambda text: text)
        self.clock = clock
        self.progress = progress
        self._down_until: dict[str, float] = down_until if down_until is not None else {}

    def _emit_model(self, session_id: str, ref: ModelRef) -> None:
        if self.progress is None:
            return
        try:
            self.progress(Progress(
                session_id=session_id, kind="model", data={"model": ref.model},
            ))
        except Exception:
            pass

    def _now(self) -> float:
        return self.clock() if self.clock is not None else time.monotonic()

    def _is_down(self, provider: str, now: float) -> bool:
        return self._down_until.get(provider, 0.0) > now

    def capabilities(self) -> Capabilities:
        if not self.chain:
            return Capabilities(
                enforces_access=False, sandboxed=False, resume=False, usage=False,
                max_access=Access.READ,
            )
        caps = [harness.capabilities() for _, harness in self.chain]
        rank = {Access.READ: 0, Access.VERIFY: 1, Access.WRITE: 2}
        max_access = min(
            (item.max_access for item in caps),
            key=lambda access: rank.get(access, 2),
        )
        return Capabilities(
            enforces_access=all(item.enforces_access for item in caps),
            sandboxed=all(item.sandboxed for item in caps),
            resume=all(item.resume for item in caps),
            usage=all(item.usage for item in caps),
            max_access=max_access,
        )

    def _record_path(self, base: str) -> Path | None:
        if self.records_dir is None or not SESSION_ID_RE.fullmatch(base):
            return None
        return self.records_dir / f"{base}.json"

    def _read_record(self, base: str) -> dict[str, Any] | None:
        path = self._record_path(base)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            index = int(data["chain_index"])
            count = int(data["handover_count"])
            session_id = data["session_id"]
            task = data["task"]
        except (KeyError, TypeError, ValueError):
            return None
        if not isinstance(session_id, str) or not isinstance(task, str):
            return None
        if not 0 <= index < len(self.chain) or count < 0:
            return None
        raw_handovers = data.get("handovers", [])
        handovers = (
            [item for item in raw_handovers if isinstance(item, str)]
            if isinstance(raw_handovers, list) else []
        )
        return {
            "chain_index": index,
            "handover_count": count,
            "session_id": session_id,
            "task": task,
            "handovers": handovers,
        }

    def _write_record(
        self,
        base: str,
        index: int,
        count: int,
        session_id: str,
        task: str,
        handovers: Sequence[str],
    ) -> None:
        path = self._record_path(base)
        if path is None:
            return
        assert self.records_dir is not None
        self.records_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = _redact_value({
            "chain_index": index,
            "handover_count": count,
            "session_id": session_id,
            "task": task,
            "handovers": list(handovers),
        }, self.redact)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.records_dir), prefix=".tmp-", suffix=".json",
        )
        handle = None
        try:
            os.fchmod(fd, 0o600)
            handle = os.fdopen(
                fd, "w", encoding="utf-8", errors="backslashreplace",
            )
            fd = -1
            with handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            os.chmod(path, 0o600)
        except BaseException:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _delete_record(self, base: str) -> None:
        path = self._record_path(base)
        if path is None:
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def _safe_reason(self, text: str | None) -> str:
        if not text:
            return "model unavailable"
        return cap_text(scrub_host_paths(self.redact(text)), MAX_ERROR_CHARS)

    def _cooldown_info(self, provider: str) -> tuple[str, bool]:
        entry = self._down_until.get(provider)
        reason = getattr(entry, "reason", None)
        permanent = bool(getattr(entry, "permanent", False))
        if isinstance(reason, str) and reason:
            return reason, permanent
        return "cooling down", False

    def _unavailable_error(
        self,
        outcomes: dict[int, tuple[str, bool, bool]],
    ) -> str:
        parts: list[str] = []
        for position, (ref, _) in enumerate(self.chain):
            reason, _permanent, cooling = outcomes.get(
                position, ("unavailable earlier", False, False),
            )
            if cooling:
                if reason and reason != "cooling down":
                    parts.append(f"{ref}: cooling down ({reason})")
                else:
                    parts.append(f"{ref}: cooling down")
            else:
                parts.append(f"{ref}: {reason}")
        return "all models are unavailable: " + "; ".join(parts)

    def run(self, request: RoleRequest) -> RoleResult:
        if not self.chain:
            return RoleResult(
                status=Status.LIMIT,
                session_id=request.session_id,
                error="no models configured",
            )
        base = request.session_id
        record = self._read_record(base)
        outcomes: dict[int, tuple[str, bool, bool]] = {}
        if record is not None:
            index = record["chain_index"]
            handover_count = record["handover_count"]
            session_id = record["session_id"]
            task = record["task"]
            handovers = list(record["handovers"])
            earlier_reasons: dict[str, str] = {}
            for entry in handovers:
                head, separator, why = entry.partition(": ")
                source = head.partition(" -> ")[0]
                if separator and source:
                    earlier_reasons[source] = why
            for position in range(index):
                ref = self.chain[position][0]
                cool_reason, permanent = self._cooldown_info(ref.provider)
                reason = earlier_reasons.get(str(ref)) or cool_reason
                outcomes[position] = (reason, permanent, cool_reason != "cooling down")
        else:
            now = self._now()
            index = -1
            for candidate, (ref, _) in enumerate(self.chain):
                if not self._is_down(ref.provider, now):
                    index = candidate
                    break
                reason, permanent = self._cooldown_info(ref.provider)
                outcomes[candidate] = (reason, permanent, True)
            if index < 0:
                return RoleResult(
                    status=Status.LIMIT,
                    session_id=base,
                    error=self._unavailable_error(outcomes),
                    permanent=all(item[1] for item in outcomes.values()),
                )
            handover_count = 0
            session_id = base
            task = request.task
            handovers = []
            if index > 0:
                chosen = self.chain[index][0]
                for skipped, _ in self.chain[:index]:
                    handovers.append(f"{skipped} -> {chosen}: cooling down")
                self._write_record(
                    base, index, handover_count, session_id, task, handovers,
                )

        while True:
            ref, harness = self.chain[index]
            current = replace(
                request,
                model=ref,
                session_id=session_id,
                task=task,
            )
            self._emit_model(session_id, ref)
            try:
                result = harness.run(current)
            except Exception as exc:
                message = str(exc).strip()
                detail = (
                    f"{type(exc).__name__}: {message}"
                    if message else type(exc).__name__
                )
                return RoleResult(
                    status=Status.FAILED,
                    text="",
                    output=None,
                    session_id=session_id,
                    model=ref.model,
                    error=scrub_host_paths(
                        self.redact(f"harness error: {detail}")
                    ),
                    handovers=tuple(handovers),
                )
            if result.status != Status.LIMIT:
                return replace(
                    result,
                    permanent=False,
                    handovers=tuple(handovers) + tuple(result.handovers),
                )

            now = self._now()
            reason = self._safe_reason(result.error)
            permanent = bool(result.permanent)
            outcomes[index] = (reason, permanent, False)
            if not permanent:
                self._down_until[ref.provider] = _Cooldown(
                    now + self.cooldown, reason, permanent,
                )
            next_index = -1
            for candidate in range(index + 1, len(self.chain)):
                next_ref = self.chain[candidate][0]
                if not self._is_down(next_ref.provider, now):
                    next_index = candidate
                    break
                cool_reason, cool_permanent = self._cooldown_info(next_ref.provider)
                outcomes[candidate] = (cool_reason, cool_permanent, True)
            if next_index < 0:
                self._delete_record(base)
                all_permanent = (
                    len(outcomes) == len(self.chain)
                    and all(item[1] for item in outcomes.values())
                )
                return replace(
                    result,
                    error=self._unavailable_error(outcomes),
                    permanent=all_permanent,
                    handovers=tuple(handovers) + tuple(result.handovers),
                )
            if handover_count >= self.max_handovers:
                self._delete_record(base)
                return replace(
                    result,
                    error=reason,
                    permanent=False,
                    handovers=tuple(handovers) + tuple(result.handovers),
                )
            next_ref = self.chain[next_index][0]
            handovers.append(f"{ref} -> {next_ref}: {reason}")
            handover_count += 1
            session_id = f"{base}.h{handover_count}"
            task = _takeover_task(
                request.task, ref, next_ref, reason, result.text or "",
            )
            self._write_record(
                base, next_index, handover_count, session_id, task, handovers,
            )
            index = next_index
