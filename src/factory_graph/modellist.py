"""Model lists for configured providers, fetched on demand and kept in memory."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

import httpx2  # noqa: F401  (tests replace httpx2.Client on this module)

from . import external
from .config import ProviderConfig
from .keys import KeyRing
from .secrets import SecretStore
from .providerfetch import (
    CACHE_S,
    CLI_MODELS_ARGV,
    CLI_OUTPUT,
    CLI_TIMEOUT_S,
    CONNECT_S,
    MAX_BYTES,
    TOTAL_S,
    WAIT_S,
    Fetcher,
    Problem as _Problem,
    http_json,
    now_iso as _now,
    run_cli,
)

MAX_MODELS = 2000
MAX_ID = 200
MAX_DETAIL = 120

FIXED_CLAUDE_MODELS = (
    "opus", "sonnet", "haiku", "fable",
    "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2",
)
_NON_TEXT_TYPES = frozenset({
    "embedding", "image", "video", "transcription", "speech", "decision",
})
_CLI_ARGV = CLI_MODELS_ARGV
_CLI_INPUT = (
    b'{"type":"control_request","request_id":"1",'
    b'"request":{"subtype":"initialize"}}\n'
)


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


class ModelList(Fetcher):
    _kind = "models"
    _thread_prefix = "modellist"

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
        super().__init__(
            providers, keys, state_dir,
            env=env, clock=clock, wall_clock=wall_clock,
        )

    def _cache_seconds(self) -> float:
        return CACHE_S

    def _wait_seconds(self) -> float:
        return WAIT_S

    def _copy_result(self, result: Mapping[str, Any]) -> dict[str, Any]:
        return _copy_result(result)

    def _empty_failure(
        self, provider: ProviderConfig, problem: str,
    ) -> dict[str, Any]:
        if provider.harness == "claude-code":
            return {
                "models": _fixed_models(), "source": "fixed", "fetched_at": None,
                "truncated": False, "problem": problem,
            }
        return {
            "models": [], "source": "none", "fetched_at": None,
            "truncated": False, "problem": problem,
        }

    def _http_models(
        self, provider: ProviderConfig, key: str, url: str,
    ) -> tuple[list[dict[str, Any]], bool]:
        data = http_json(
            provider, key, url,
            connect_s=CONNECT_S, total_s=TOTAL_S, max_bytes=MAX_BYTES,
        )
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
        events = run_cli(
            provider,
            env=env, cwd=self._state_dir, argv=_CLI_ARGV,
            timeout_s=CLI_TIMEOUT_S, max_output=CLI_OUTPUT, stdin=_CLI_INPUT,
        )
        found: list[Any] | None = None
        for parsed in events:
            if found is None:
                found = _find_cli_models(parsed)
        if found is None:
            raise _Problem("bad_reply")
        return _models_from_cli(found)

    def _load(
        self, provider_id: str, provider: ProviderConfig,
    ) -> tuple[dict[str, Any], bool]:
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
        return _live_result(models, truncated, self._wall()), True
