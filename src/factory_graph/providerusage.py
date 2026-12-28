"""Remaining account usage per provider, fetched on demand and kept in memory."""
from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import external
from .config import ProviderConfig
from .keys import KeyRing
from .providerfetch import (
    CACHE_S,
    CLI_OUTPUT,
    CLI_TIMEOUT_S,
    CLI_USAGE_ARGV,
    CONNECT_S,
    MAX_BYTES,
    TOTAL_S,
    WAIT_S,
    Fetcher,
    Problem as _Problem,
    http_json,
    run_cli,
)

OPENCODE_USAGE_URL = "https://opencode.ai/inference/go/v1/usage"

_GO_METERS = (("rolling", "session"), ("weekly", "weekly"), ("monthly", "monthly"))
_CLAUDE_KINDS = {"session": "session", "weekly_all": "weekly"}


def _live_result(meters: list[dict[str, Any]], fetched_at: str) -> dict[str, Any]:
    return {"meters": meters, "fetched_at": fetched_at, "problem": None}


def _percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(number) or number < 0 or number > 100:
        return None
    return number


def _resets_at(value: Any) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if (
        not isinstance(value, str) or not value or len(value) > 64
        or external.hidden(value) is not None
        or any(char in "\r\n\t" for char in value)
    ):
        return False, None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        return True, parsed.isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return False, None


def _opencode_go_url(base_url: str | None) -> bool:
    if not isinstance(base_url, str):
        return False
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == "opencode.ai"
        and port in (None, 443)
        and parts.username is None and parts.password is None
        and parts.path.startswith("/inference/go/")
        and not parts.query and not parts.fragment
    )


def _go_meters(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise _Problem("bad_reply")
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise _Problem("bad_reply")
    meters: list[dict[str, Any]] = []
    for raw_name, name in _GO_METERS:
        if raw_name not in usage:
            continue
        raw = usage[raw_name]
        if not isinstance(raw, dict):
            raise _Problem("bad_reply")
        status = raw.get("status")
        if not isinstance(status, str) or status not in ("ok", "rate-limited"):
            raise _Problem("bad_reply")
        percent = _percent(raw.get("percent"))
        if percent is None:
            raise _Problem("bad_reply")
        ok, resets_at = _resets_at(raw.get("resetsAt"))
        if not ok:
            raise _Problem("bad_reply")
        meters.append({
            "name": name,
            "percent": percent,
            "resets_at": resets_at,
            "limited": status == "rate-limited",
        })
    if not meters:
        raise _Problem("bad_reply")
    return meters


def _claude_report(events: list[dict[str, Any]]) -> dict[str, Any]:
    report: Any = None
    for event in events:
        if event.get("type") != "assistant" or "usage_report" not in event:
            continue
        report = event.get("usage_report")
        break
    if not isinstance(report, dict):
        raise _Problem("not_offered")
    rate = report.get("rate_limits")
    if not isinstance(rate, dict):
        raise _Problem("not_offered")
    if not isinstance(rate.get("limits"), list):
        raise _Problem("not_offered")
    return report


def _claude_meters(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    report = _claude_report(events)
    limits = report["rate_limits"]["limits"]
    meters: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in limits:
        if not isinstance(row, dict):
            continue
        kind = row.get("kind")
        if not isinstance(kind, str):
            continue
        name = _CLAUDE_KINDS.get(kind)
        if name is None or name in seen:
            continue
        percent = _percent(row.get("percent"))
        if percent is None:
            raise _Problem("bad_reply")
        ok, resets_at = _resets_at(row.get("resets_at"))
        if not ok:
            raise _Problem("bad_reply")
        meters.append({
            "name": name,
            "percent": percent,
            "resets_at": resets_at,
            "limited": percent >= 100.0,
        })
        seen.add(name)
    return meters


class UsageList(Fetcher):
    _kind = "usage"
    _thread_prefix = "providerusage"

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
        return {
            "meters": [
                {
                    "name": item["name"],
                    "percent": item["percent"],
                    "resets_at": item.get("resets_at"),
                    "limited": bool(item["limited"]),
                }
                for item in result.get("meters", [])
            ],
            "fetched_at": result.get("fetched_at"),
            "problem": result.get("problem"),
        }

    def _empty_failure(
        self, provider: ProviderConfig, problem: str,
    ) -> dict[str, Any]:
        return {"meters": [], "fetched_at": None, "problem": problem}

    def _claude_usage(self, provider: ProviderConfig) -> list[dict[str, Any]]:
        from .harness import claude_code

        env = (
            claude_code._filtered_env(self._env)
            if self._env is not None else claude_code._filtered_env()
        )
        events = run_cli(
            provider,
            env=env, cwd=self._state_dir, argv=CLI_USAGE_ARGV,
            timeout_s=CLI_TIMEOUT_S, max_output=CLI_OUTPUT,
        )
        return _claude_meters(events)

    def _load(
        self, provider_id: str, provider: ProviderConfig,
    ) -> tuple[dict[str, Any], bool]:
        if provider.harness == "claude-code":
            try:
                meters = self._claude_usage(provider)
            except _Problem as exc:      # an experimental report: another shape means that this CLI does not offer it
                raise _Problem("not_offered" if exc.problem == "bad_reply" else exc.problem) from None
        elif provider.harness == "native":
            if not _opencode_go_url(provider.base_url):
                raise _Problem("not_offered")
            key = self._key_for(provider)
            if key is None:
                raise _Problem("no_key")
            data = http_json(
                provider, key, OPENCODE_USAGE_URL,
                connect_s=CONNECT_S, total_s=TOTAL_S, max_bytes=MAX_BYTES,
            )
            meters = _go_meters(data)
        else:
            raise _Problem("not_offered")
        return _live_result(meters, self._wall()), True
