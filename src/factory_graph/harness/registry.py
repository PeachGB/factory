"""Resolve `[harnesses]` entries (`module:factory`) into harness instances."""
from __future__ import annotations

import dataclasses
import importlib
from collections.abc import Mapping
from typing import Any

from ..contracts import Harness, HarnessDeps, HarnessFactory


class RegistryError(ValueError):
    """A harness factory could not be loaded or did not return a harness."""


def _split_spec(spec: str) -> tuple[str, str]:
    if not isinstance(spec, str) or spec.count(":") != 1:
        raise RegistryError(f"harness spec {spec!r} must be 'module:factory'")
    module_name, attr_name = spec.split(":", 1)
    if not module_name or not attr_name:
        raise RegistryError(f"harness spec {spec!r} must be 'module:factory'")
    return module_name, attr_name


def load_factory(spec: str) -> HarnessFactory:
    """Import the module and return the factory object named by `spec`."""
    module_name, attr_name = _split_spec(spec)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise RegistryError(
            f"cannot import harness module {module_name!r} from {spec!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    missing = object()
    factory = getattr(module, attr_name, missing)
    if factory is missing:
        raise RegistryError(
            f"harness module {module_name!r} has no attribute {attr_name!r} (spec {spec!r})"
        )
    problems = _harness_problems(factory)
    if not callable(factory) and problems:
        raise RegistryError(
            f"harness factory {spec!r} is not callable and does not implement "
            f"Harness ({', '.join(problems)} missing)"
        )
    if not callable(factory):
        raise RegistryError(f"harness factory {spec!r} is not callable")
    return factory  # type: ignore[return-value]


def _harness_problems(value: Any) -> list[str]:
    if isinstance(value, type):
        return ["instance (got a class)"]
    problems: list[str] = []
    if not isinstance(getattr(value, "name", None), str):
        problems.append("name")
    if not callable(getattr(value, "run", None)):
        problems.append("run")
    if not callable(getattr(value, "capabilities", None)):
        problems.append("capabilities")
    return problems


def load_harness(
    spec: str,
    provider: str,
    settings: Mapping[str, Any] | Any,
    deps: HarnessDeps,
) -> Harness:
    """Call the factory named by `spec` and validate that it returned a Harness."""
    factory = load_factory(spec)
    if not isinstance(settings, Mapping):
        settings = _provider_settings(settings)
    try:
        harness = factory(provider, settings, deps)
    except RegistryError:
        raise
    except Exception as exc:
        raise RegistryError(
            f"harness factory {spec!r} failed for provider {provider!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    problems = _harness_problems(harness)
    if problems:
        raise RegistryError(
            f"harness factory {spec!r} did not return a Harness: "
            f"missing {', '.join(problems)}"
        )
    return harness


def _provider_settings(provider_config: Any) -> dict[str, Any]:
    if isinstance(provider_config, Mapping):
        raw = dict(provider_config)
    elif dataclasses.is_dataclass(provider_config):
        raw = dataclasses.asdict(provider_config)
    elif hasattr(provider_config, "__dict__"):
        raw = dict(vars(provider_config))
    else:
        raise RegistryError(f"cannot read provider settings from {provider_config!r}")
    return {key: value for key, value in raw.items() if value is not None}


def harness_for_provider(config: Any, provider: str, deps: HarnessDeps) -> Harness:
    """Build one provider's harness from a loaded Config object."""
    providers = getattr(config, "providers", None)
    harnesses = getattr(config, "harnesses", None)
    if not isinstance(providers, Mapping) or provider not in providers:
        raise RegistryError(f"unknown provider {provider!r}")
    if not isinstance(harnesses, Mapping):
        raise RegistryError("config has no harnesses table")
    provider_config = providers[provider]
    settings = _provider_settings(provider_config)
    harness_name = settings.get("harness") or "native"
    spec = harnesses.get(harness_name)
    if not isinstance(spec, str):
        raise RegistryError(
            f"provider {provider!r} uses unknown harness {harness_name!r}"
        )
    return load_harness(spec, provider, settings, deps)


def build_harnesses(config: Any, deps: HarnessDeps) -> dict[str, Harness]:
    """Build one harness per configured provider, keyed by provider name."""
    providers = getattr(config, "providers", None)
    if not isinstance(providers, Mapping):
        raise RegistryError("config has no providers table")
    return {
        provider: harness_for_provider(config, provider, deps)
        for provider in providers
    }

