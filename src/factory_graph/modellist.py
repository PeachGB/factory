"""Model lists for configured providers, fetched on demand and kept in memory."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx2

from . import __version__, external, proc
from .config import ProviderConfig
from .keys import KeyStoreError, KeyValidationError, KeyRing
from .secrets import SecretStore

logger = logging.getLogger(__name__)
_MONOTONIC = time.monotonic

CACHE_S = 600.0
CONNECT_S = 5.0
TOTAL_S = 10.0
WAIT_S = 12.0
MAX_BYTES = 4 * 1024 * 1024
MAX_MODELS = 2000
MAX_ID = 200
MAX_DETAIL = 120
CLI_TIMEOUT_S = 10.0
CLI_OUTPUT = 1024 * 1024

FIXED_CLAUDE_MODELS = (
    "opus", "sonnet", "haiku", "fable",
    "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2",
)
_NON_TEXT_TYPES = frozenset({
    "embedding", "image", "video", "transcription", "speech", "decision",
})
_CLI_ARGV = (
    "-p", "--input-format", "stream-json", "--output-format", "stream-json",
    "--verbose", "--restricted", "--strict-mcp-config", "--tools", "",
    "--no-session-persistence", "--disable-slash-commands", "--no-chrome",
)
_CLI_INPUT = (
    b'{"type":"control_request","request_id":"1",'
    b'"request":{"subtype":"initialize"}}\n'
)


class _Problem(Exception):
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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _fixed_models() -> list[dict[str, Any]]:
    return [{"id": model, "detail": None} for model in FIXED_CLAUDE_MODELS]


def _copy_result(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "models": [
            {"id": item["id"], "detail": item.get("detail")}
            for item in result.get("models", [])
        ],
        "source": result["source"],
        "fetched_at": result.get("fetched_at"),
        "truncated": bool(result.get("truncated")),
        "problem": result.get("problem"),
    }


def _live_result(
    models: list[dict[str, Any]], truncated: bool, fetched_at: str,
) -> dict[str, Any]:
    return {
        "models": models, "source": "live", "fetched_at": fetched_at,
        "truncated": truncated, "problem": None,
    }


def _valid_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_ID
        and not any(char.isspace() for char in value)
        and external.hidden(value) is None
    )


def _clean_detail(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > MAX_DETAIL:
        return None
    if external.hidden(value) is not None or any(char in "\r\n\t" for char in value):
        return None
    return value


def _redactor(key: str | None) -> SecretStore | None:
    return SecretStore({"key": key}) if key else None


def _leaks(value: str, secret: SecretStore | None) -> bool:
    return secret is not None and secret.redact(value) != value


def _models_from_items(
    kind: str,
    items: list[Any],
    truncated: bool,
    key: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    secret = _redactor(key)
    seen: set[str] = set()
    models: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not _valid_id(model_id) or model_id in seen:
            continue
        if kind == "openai":
            kind_value = item.get("type")
            if isinstance(kind_value, str) and kind_value.strip().lower() in _NON_TEXT_TYPES:
                continue
        raw_detail = item.get("display_name") or item.get("name")
        detail = _clean_detail(raw_detail)
        if _leaks(model_id, secret) or (
            isinstance(raw_detail, str) and _leaks(raw_detail, secret)
        ) or (detail is not None and _leaks(detail, secret)):
            continue
        models.append({"id": model_id, "detail": detail})
        seen.add(model_id)
    if len(models) > MAX_MODELS:
        models = models[:MAX_MODELS]
        truncated = True
    return models, truncated


def _find_cli_models(value: Any) -> list[Any] | None:
    if not isinstance(value, dict):
        return None
    response = value.get("response")
    if not isinstance(response, dict):
        return None
    inner = response.get("response")
    if not isinstance(inner, dict):
        return None
    models = inner.get("models")
    return models if isinstance(models, list) else None


def _models_from_cli(items: list[Any]) -> tuple[list[dict[str, Any]], bool]:
    parsed = [
        item for item in items
        if isinstance(item, dict)
    ]
    seen: set[str] = set()
    models: list[dict[str, Any]] = []
    for item in parsed:
        value = item.get("value")
        if not isinstance(value, str) or value == "default":
            continue
        if not _valid_id(value) or value in seen:
            continue
        detail = _clean_detail(item.get("resolvedModel"))
        models.append({"id": value, "detail": detail})
        seen.add(value)
    for item in parsed:
        resolved = item.get("resolvedModel")
        if not isinstance(resolved, str) or not _valid_id(resolved) or resolved in seen:
            continue
        models.append({"id": resolved, "detail": None})
        seen.add(resolved)
    truncated = len(models) > MAX_MODELS
    return models[:MAX_MODELS], truncated


class ModelList:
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
        self._wall = wall_clock or _now
        self._lock = threading.RLock()
        self._cache: dict[str, _Cached] = {}
        self._jobs: dict[str, _Job] = {}
        self.generation = 0

    def invalidate(self) -> None:
        with self._lock:
            self.generation += 1
            self._cache.clear()
            self._jobs.clear()

    def _cached(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._cache.get(provider_id)
            return None if entry is None else _copy_result(entry.result)

    def _failure_result(
        self, provider_id: str, provider: ProviderConfig, problem: str,
    ) -> dict[str, Any]:
        cached = self._cached(provider_id)
        if cached is not None:
            cached["problem"] = problem
            return cached
        if provider.harness == "claude-code":
            return {
                "models": _fixed_models(), "source": "fixed", "fetched_at": None,
                "truncated": False, "problem": problem,
            }
        return {
            "models": [], "source": "none", "fetched_at": None,
            "truncated": False, "problem": problem,
        }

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

    def _http_models(
        self, provider: ProviderConfig, key: str, url: str,
    ) -> tuple[list[dict[str, Any]], bool]:
        headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": f"factory-graph/{__version__}",
        }
        if provider.kind == "anthropic":
            headers["anthropic-version"] = "2026-10-21"
        timeout = httpx2.Timeout(
            connect=CONNECT_S, read=TOTAL_S, write=TOTAL_S, pool=CONNECT_S,
        )
        deadline = _MONOTONIC() + TOTAL_S
        body = bytearray()
        try:
            with httpx2.Client(
                follow_redirects=False, timeout=timeout, trust_env=False,
            ) as client:
                with client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if 300 <= status < 400:
                        raise _Problem("bad_reply")
                    if status in (401, 403):
                        raise _Problem("refused")
                    if status in (404, 405):
                        raise _Problem("not_offered")
                    if status == 429 or status >= 500:
                        raise _Problem("unreachable")
                    if not 200 <= status < 300:
                        raise _Problem("bad_reply")
                    if "content-encoding" in response.headers:
                        raise _Problem("bad_reply")
                    for chunk in response.iter_raw():
                        if _MONOTONIC() > deadline:
                            raise _Problem("timeout")
                        if len(body) + len(chunk) > MAX_BYTES:
                            raise _Problem("bad_reply")
                        body.extend(chunk)
                    if _MONOTONIC() > deadline:
                        raise _Problem("timeout")
        except _Problem:
            raise
        except (httpx2.TimeoutException, TimeoutError):
            raise _Problem("timeout") from None
        except (httpx2.InvalidURL, ValueError):
            raise _Problem("address") from None
        except (httpx2.TransportError, OSError):
            raise _Problem("unreachable") from None
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            raise _Problem("bad_reply") from None
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise _Problem("bad_reply") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise _Problem("bad_reply")
        truncated = provider.kind == "anthropic" and data.get("has_more") is True
        models, truncated = _models_from_items(provider.kind or "", data["data"], truncated, key)
        return models, truncated

    def _claude_models(self, provider: ProviderConfig) -> tuple[list[dict[str, Any]], bool]:
        from .harness import claude_code

        env = (
            claude_code._filtered_env(self._env)
            if self._env is not None else claude_code._filtered_env()
        )
        binary = provider.binary or "claude"
        if os.path.isabs(binary):
            path = binary
        else:
            path = shutil.which(binary, path=env.get("PATH"))
        if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise _Problem("unreachable")
        try:
            result = proc.run(
                [str(path), *_CLI_ARGV],
                env=env, cwd=self._state_dir, timeout_s=CLI_TIMEOUT_S,
                max_output=CLI_OUTPUT, stdin=_CLI_INPUT,
            )
        except OSError:
            raise _Problem("unreachable") from None
        if result.timed_out:
            raise _Problem("timeout")
        if result.exit_code != 0 or result.truncated:
            raise _Problem("bad_reply")
        try:
            text = result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise _Problem("bad_reply") from None
        found: list[Any] | None = None
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except (ValueError, RecursionError):
                raise _Problem("bad_reply") from None
            if not isinstance(parsed, dict):
                raise _Problem("bad_reply")
            if found is None:
                found = _find_cli_models(parsed)
        if found is None:
            raise _Problem("bad_reply")
        return _models_from_cli(found)

    def _provider_or_raise(self, provider_id: str) -> ProviderConfig:
        provider = self._providers().get(provider_id)
        if provider is None:
            raise KeyError(provider_id)
        return provider

    def _fetch(
        self, provider_id: str, provider: ProviderConfig,
    ) -> tuple[dict[str, Any], bool]:
        try:
            if provider.harness == "claude-code":
                models, truncated = self._claude_models(provider)
            else:
                if provider.harness != "native" or provider.kind not in ("openai", "anthropic"):
                    raise _Problem("not_offered")
                key = self._key_for(provider)
                if key is None:
                    raise _Problem("no_key")
                if provider.kind == "openai":
                    base = provider.base_url or "https://api.openai.com/v1"
                    suffix = "/models"
                else:
                    base = provider.base_url or "https://api.anthropic.com"
                    suffix = "/v1/models?limit=1000"
                from .api.h_providers import _safe_url
                if not _safe_url(base):
                    raise _Problem("address")
                url = base.rstrip("/") + suffix
                models, truncated = self._http_models(provider, key, url)
        except _Problem as exc:
            return self._failure_result(provider_id, provider, exc.problem), False
        return _live_result(models, truncated, self._wall()), True

    def _worker(self, job: _Job) -> None:
        result: dict[str, Any] | None = None
        cacheable = False
        try:
            result, cacheable = self._fetch(job.provider_id, job.provider)
        except Exception as exc:
            logger.debug(
                "provider %s models failed (%s)", job.provider_id, type(exc).__name__,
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
                    result=result, expires_at=self._clock() + CACHE_S,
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
                return None, _copy_result(cached.result)
            job = self._jobs.get(provider_id)
            if job is None:
                job = _Job(provider_id=provider_id, provider=provider, generation=self.generation)
                self._jobs[provider_id] = job
                threading.Thread(
                    target=self._worker, args=(job,), daemon=True,
                    name=f"modellist-{provider_id}",
                ).start()
            return job, None

    def get(self, provider_id: str, refresh: bool = False) -> dict[str, Any]:
        job, ready = self._submit(provider_id, refresh)
        if ready is not None:
            return ready
        assert job is not None
        if job.event.wait(WAIT_S):
            with self._lock:
                return _copy_result(job.result or self._failure_result(
                    provider_id, job.provider, "timeout",
                ))
        with self._lock:
            job.abandoned = True
            return _copy_result(self._failure_result(provider_id, job.provider, "timeout"))

    async def get_async(self, provider_id: str, refresh: bool = False) -> dict[str, Any]:
        job, ready = self._submit(provider_id, refresh)
        if ready is not None:
            return ready
        assert job is not None
        deadline = _MONOTONIC() + WAIT_S
        while not job.event.is_set():
            if _MONOTONIC() >= deadline:
                with self._lock:
                    job.abandoned = True
                    return _copy_result(self._failure_result(
                        provider_id, job.provider, "timeout",
                    ))
            await asyncio.sleep(0.01)
        with self._lock:
            return _copy_result(job.result or self._failure_result(
                provider_id, job.provider, "timeout",
            ))
