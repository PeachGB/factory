"""Render caught errors for prompts and tickets without host paths or secrets."""
from __future__ import annotations

import re
from collections.abc import Callable

# Absolute POSIX paths, but not URL paths (the leading "/" after scheme/Host is
# preceded by ":" or another "/") or ordinary relative paths.
_ABS_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s\"'`<>()\[\]{};,]+)")


MAX_ERROR_CHARS = 500


def cap_text(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    """Cap text to limit characters, marking truncation with an ellipsis."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[:limit - 1] + "…"


def scrub_host_paths(text: str) -> str:
    """Replace absolute host paths with <path>."""
    if not text:
        return text
    return _ABS_PATH_RE.sub("<path>", text)


def exception_text(
    exc: BaseException,
    redact: Callable[[str], str],
    *,
    prefix: str = "",
) -> str:
    """Exception class and redacted message, without absolute host paths."""
    message = str(exc).strip()
    detail = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    text = f"{prefix}{detail}" if prefix else detail
    return scrub_host_paths(redact(text))


def utf8_safe(value):
    """Recursively make strings UTF-8 encodable with backslashreplace."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return value.encode("utf-8", "backslashreplace").decode("utf-8")
        return value
    if isinstance(value, list):
        return [utf8_safe(item) for item in value]
    if isinstance(value, tuple):
        return [utf8_safe(item) for item in value]
    if isinstance(value, dict):
        return {
            (utf8_safe(key) if isinstance(key, str) else key): utf8_safe(item)
            for key, item in value.items()
        }
    return value
