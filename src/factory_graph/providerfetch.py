"""Shared bounded requests, cache and single-flight jobs for provider data."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx2

from . import __version__, proc
from .config import ProviderConfig
from .keys import KeyStoreError, KeyValidationError, KeyRing

logger = logging.getLogger(__name__)
_MONOTONIC = time.monotonic

CACHE_S = 600.0
CONNECT_S = 5.0
TOTAL_S = 10.0
WAIT_S = 12.0
MAX_BYTES = 4 * 1024 * 1024
CLI_TIMEOUT_S = 10.0
CLI_OUTPUT = 1024 * 1024

CLI_STREAM = ("--output-format", "stream-json", "--verbose")
CLI_ISOLATION = (
    "--restricted", "--strict-mcp-config", "--tools", "",
    "--no-session-persistence", "--no-chrome",
)
CLI_MODELS_ARGV = (
    "-p", "--input-format", "stream-json", *CLI_STREAM,
    "--restricted", "--strict-mcp-config", "--tools", "",
    "--no-session-persistence", "--disable-slash-commands", "--no-chrome",
)
CLI_USAGE_ARGV = ("-p", "/usage", *CLI_STREAM, *CLI_ISOLATION)


class Problem(Exception):
    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


@dataclass
class _Job:
    provider_id: str
    provider: ProviderConfig
    generation: int
    event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    abandoned: bool = False


@dataclass(frozen=True)
class _Cached:
    result: dict[str, Any]
    expires_at: float


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def http_json(
    provider: ProviderConfig,
    key: str,
    url: str,
    *,
    connect_s: float = CONNECT_S,
    total_s: float = TOTAL_S,
    max_bytes: int = MAX_BYTES,
) -> Any:
    """One bounded, non-redirecting JSON GET; errors carry only a problem word."""
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": f"factory-graph/{__version__}",
    }
    if provider.kind == "anthropic":
        headers["anthropic-version"] = "2026-10-21"
    timeout = httpx2.Timeout(
        connect=connect_s, read=total_s, write=total_s, pool=connect_s,
    )
    deadline = _MONOTONIC() + total_s
    body = bytearray()
    try:
        with httpx2.Client(
            follow_redirects=False, timeout=timeout, trust_env=False,
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise Problem("bad_reply")
                if status in (401, 403):
                    raise Problem("refused")
                if status in (404, 405):
                    raise Problem("not_offered")
                if status == 429 or status >= 500:
                    raise Problem("unreachable")
                if not 200 <= status < 300:
                    raise Problem("bad_reply")
                if "content-encoding" in response.headers:
                    raise Problem("bad_reply")
                for chunk in response.iter_raw():
                    if _MONOTONIC() > deadline:
                        raise Problem("timeout")
                    if len(body) + len(chunk) > max_bytes:
                        raise Problem("bad_reply")
                    body.extend(chunk)
                if _MONOTONIC() > deadline:
                    raise Problem("timeout")
    except Problem:
        raise
    except (httpx2.TimeoutException, TimeoutError):
        raise Problem("timeout") from None
    except (httpx2.InvalidURL, ValueError):
        raise Problem("address") from None
    except (httpx2.TransportError, OSError):
        raise Problem("unreachable") from None
    try:
        text = bytes(body).decode("utf-8")
    except UnicodeDecodeError:
        raise Problem("bad_reply") from None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise Problem("bad_reply") from None


def run_cli(
    provider: ProviderConfig,
    *,
    env: Mapping[str, str],
    cwd: Path | str,
    argv: Sequence[str],
    timeout_s: float,
    max_output: int,
    stdin: bytes | None = None,
) -> list[dict[str, Any]]:
    """Run an isolated CLI command and return its JSON stream events."""
    binary = provider.binary or "claude"
    if os.path.isabs(binary):
        path = binary
    else:
        path = shutil.which(binary, path=env.get("PATH"))
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise Problem("unreachable")
    try:
        result = proc.run(
            [str(path), *argv],
            env=env, cwd=cwd, timeout_s=timeout_s,
            max_output=max_output, stdin=stdin,
        )
    except OSError:
        raise Problem("unreachable") from None
    if result.timed_out:
        raise Problem("timeout")
    if result.exit_code != 0 or result.truncated:
        raise Problem("bad_reply")
    try:
        text = result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise Problem("bad_reply") from None
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            raise Problem("bad_reply") from None
        if not isinstance(parsed, dict):
            raise Problem("bad_reply")
        events.append(parsed)
    return events


class Fetcher:
    """One cached fetch per provider, single-flight, cleared as a whole."""

    _kind = "data"
    _thread_prefix = "providerfetch"

    def __init__(
        self,
        providers: Callable[[], Mapping[str, ProviderConfig]],
        keys: KeyRing | Callable[[], KeyRing | None] | None,
        state_dir: str | Path,
        *,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], str] | None = None,
    ) -> None:
        self._providers = providers
        self._keys = keys
        self._state_dir = Path(state_dir)
        self._env = env
        self._clock = clock or (lambda: time.monotonic())
        self._wall = wall_clock or now_iso
        self._lock = threading.RLock()
        self._cache: dict[str, _Cached] = {}
        self._jobs: dict[str, _Job] = {}
        self.generation = 0

    def _cache_seconds(self) -> float:
        return CACHE_S

    def _wait_seconds(self) -> float:
        return WAIT_S

    def _copy_result(self, result: Mapping[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _empty_failure(self, provider: ProviderConfig, problem: str) -> dict[str, Any]:
        raise NotImplementedError

    def _load(
        self, provider_id: str, provider: ProviderConfig,
    ) -> tuple[dict[str, Any], bool]:
        raise NotImplementedError

    def invalidate(self) -> None:
        with self._lock:
            self.generation += 1
            self._cache.clear()
            self._jobs.clear()

    def _cached(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._cache.get(provider_id)
            return None if entry is None else self._copy_result(entry.result)

    def _failure_result(
        self, provider_id: str, provider: ProviderConfig, problem: str,
    ) -> dict[str, Any]:
        cached = self._cached(provider_id)
        if cached is not None:
            cached["problem"] = problem
            return cached
        return self._empty_failure(provider, problem)

    def _key_for(self, provider: ProviderConfig) -> str | None:
        keys = self._keys() if callable(self._keys) else self._keys
        if keys is None:
            return None
        names: tuple[str | None, ...]
        if provider.kind == "anthropic" and provider.credentials == "sdk":
            names = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        else:
            names = (provider.api_key_env,)
        for name in names:
            if not name:
                continue
            try:
                value = keys.get(name)
            except (KeyValidationError, KeyStoreError):
                continue
            if value:
                return value
        return None

    def _provider_or_raise(self, provider_id: str) -> ProviderConfig:
        provider = self._providers().get(provider_id)
        if provider is None:
            raise KeyError(provider_id)
        return provider

    def _fetch(
        self, provider_id: str, provider: ProviderConfig,
    ) -> tuple[dict[str, Any], bool]:
        try:
            return self._load(provider_id, provider)
        except Problem as exc:
            return self._failure_result(provider_id, provider, exc.problem), False

    def _worker(self, job: _Job) -> None:
        result: dict[str, Any] | None = None
        cacheable = False
        try:
            result, cacheable = self._fetch(job.provider_id, job.provider)
        except Exception as exc:
            logger.debug(
                "provider %s %s failed (%s)",
                job.provider_id, self._kind, type(exc).__name__,
            )
            result = self._failure_result(job.provider_id, job.provider, "bad_reply")
            cacheable = False
        with self._lock:
            job.result = result
            if (
                cacheable and result is not None and not job.abandoned
                and job.generation == self.generation
            ):
                self._cache[job.provider_id] = _Cached(
                    result=result, expires_at=self._clock() + self._cache_seconds(),
                )
            if self._jobs.get(job.provider_id) is job:
                del self._jobs[job.provider_id]
            job.event.set()

    def _submit(
        self, provider_id: str, refresh: bool,
    ) -> tuple[_Job | None, dict[str, Any] | None]:
        provider = self._provider_or_raise(provider_id)
        now = self._clock()
        with self._lock:
            cached = self._cache.get(provider_id)
            if not refresh and cached is not None and now < cached.expires_at:
                return None, self._copy_result(cached.result)
            job = self._jobs.get(provider_id)
            if job is None:
                job = _Job(provider_id=provider_id, provider=provider, generation=self.generation)
                self._jobs[provider_id] = job
                threading.Thread(
                    target=self._worker, args=(job,), daemon=True,
                    name=f"{self._thread_prefix}-{provider_id}",
                ).start()
            return job, None

    def get(self, provider_id: str, refresh: bool = False) -> dict[str, Any]:
        job, ready = self._submit(provider_id, refresh)
        if ready is not None:
            return ready
        assert job is not None
        if job.event.wait(self._wait_seconds()):
            with self._lock:
                return self._copy_result(job.result or self._failure_result(
                    provider_id, job.provider, "timeout",
                ))
        with self._lock:
            job.abandoned = True
            return self._copy_result(self._failure_result(provider_id, job.provider, "timeout"))

    async def get_async(self, provider_id: str, refresh: bool = False) -> dict[str, Any]:
        job, ready = self._submit(provider_id, refresh)
        if ready is not None:
            return ready
        assert job is not None
        deadline = _MONOTONIC() + self._wait_seconds()
        while not job.event.is_set():
            if _MONOTONIC() >= deadline:
                with self._lock:
                    job.abandoned = True
                    return self._copy_result(self._failure_result(
                        provider_id, job.provider, "timeout",
                    ))
            await asyncio.sleep(0.01)
        with self._lock:
            return self._copy_result(job.result or self._failure_result(
                provider_id, job.provider, "timeout",
            ))
