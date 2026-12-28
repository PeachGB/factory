"""The UI language setting shared by the service and the desktop notifications."""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

SUPPORTED = ("es", "en")
FILE_NAME = "language.json"


def lang_for_locale(locale: str | None) -> str:
    return "es" if (locale or "").lower().startswith("es") else "en"


def system_language(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return lang_for_locale(source.get("LC_ALL") or source.get("LANG"))


def language_path(config_dir: Path | str) -> Path:
    return Path(config_dir) / FILE_NAME


def read_language(config_dir: Path | str, env: Mapping[str, str] | None = None) -> str:
    path = language_path(config_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return system_language(env)
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(1024)
    except OSError:
        return system_language(env)
    try:
        data = json.loads(raw.decode("utf-8"))
        value = data.get("language") if isinstance(data, dict) else None
    except (UnicodeDecodeError, ValueError):
        value = None
    return value if value in SUPPORTED else system_language(env)


def write_language(config_dir: Path | str, language: str) -> str:
    """Persist the chosen language with private permissions and return it."""
    value = language if language in SUPPORTED else "es"
    from .docstore import atomic_write

    data = (json.dumps({"language": value}, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write(language_path(config_dir), data)
    return value
