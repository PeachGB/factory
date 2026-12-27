"""API secrets kept out of the environment, prompts, logs and checkpoints."""
from __future__ import annotations

import base64
import os
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote, quote_plus

_MIN_REDACT_LEN = 8


def _encoded_forms(value: str) -> set[str]:
    forms = {
        value,
        quote(value, safe=""),
        quote_plus(value),
    }
    raw = value.encode("utf-8")
    for encoded in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
        text = encoded.decode("ascii")
        forms.add(text)
        forms.add(text.rstrip("="))
    return {form for form in forms if form}


class SecretStore:
    """Holds secret values in memory and redacts them from arbitrary text."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values: dict[str, str] = {}
        if values:
            for name, value in values.items():
                if value:
                    self._values[name] = value

    def take(self, env_names: Iterable[str] | str) -> dict[str, str]:
        """Remove the named variables from os.environ and store their values."""
        names = [env_names] if isinstance(env_names, str) else list(env_names)
        taken: dict[str, str] = {}
        for name in names:
            value = os.environ.pop(name, None)
            if value:
                self._values[name] = value
                taken[name] = value
        return taken

    def put(self, name: str, value: str) -> None:
        """Keep a loaded key in memory so it is redacted like one taken from the environment."""
        if value:
            self._values[name] = value

    def get(self, name: str) -> str | None:
        return self._values.get(name)

    def has(self, name: str) -> bool:
        return name in self._values

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._values)

    def redact(self, text: str) -> str:
        if not text:
            return text
        patterns: dict[str, str] = {}
        for name, value in self._values.items():
            if len(value) < _MIN_REDACT_LEN:
                continue
            for form in _encoded_forms(value):
                patterns.setdefault(form, name)
        for pattern in sorted(patterns, key=lambda item: (-len(item), item)):
            text = text.replace(pattern, f"[REDACTED:{patterns[pattern]}]")
        return text

    def redact_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {
                (self.redact(key) if isinstance(key, str) else key): self.redact_obj(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.redact_obj(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_obj(item) for item in value)
        return value

    def __repr__(self) -> str:
        return f"SecretStore(names={self.names!r})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("SecretStore cannot be pickled")

    def __reduce_ex__(self, protocol: int) -> Any:
        raise TypeError("SecretStore cannot be pickled")

    def __getstate__(self) -> Any:
        raise TypeError("SecretStore cannot be pickled")
