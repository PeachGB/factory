"""Strict configuration loading, XDG path resolution and role prompts."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import posixpath
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from .contracts import Access, ModelRef, Output

ROLES = (
    "lead", "product", "architect", "design", "build",
    "qa", "security", "release", "review", "chat", "intake", "splitter",
)

ROLE_OUTPUT: dict[str, Output] = {
    "lead": Output.PLAN,
    "product": Output.REPORT,
    "architect": Output.REPORT,
    "design": Output.REPORT,
    "build": Output.REPORT,
    "qa": Output.VERDICT,
    "security": Output.VERDICT,
    "release": Output.REPORT,
    "review": Output.VERDICT,
    "chat": Output.REPLY,
    "intake": Output.PREFLIGHT,
    "splitter": Output.SPLIT,
}

ROLE_DEFAULT_ACCESS: dict[str, Access] = {
    "lead": Access.READ,
    "product": Access.READ,
    "architect": Access.READ,
    "design": Access.READ,
    "build": Access.WRITE,
    "qa": Access.VERIFY,
    "security": Access.READ,
    "release": Access.READ,
    "review": Access.READ,
    "chat": Access.READ,
    "intake": Access.READ,
    "splitter": Access.READ,
}

_ACCESS_RANK = {Access.READ: 0, Access.VERIFY: 1, Access.WRITE: 2}
_TOP_LEVEL = {
    "providers", "harness", "harnesses", "roles",
    "sandbox", "limits", "git", "repos",
    "service", "default_pipelines",
}
_SETTINGS_SECTIONS = {
    "providers", "harness", "limits", "sandbox",
    "service", "default_pipelines",
}
_SANDBOX_SETTINGS = {"network", "extra_ro_paths", "command_timeout_s", "max_output_chars"}
_LIMIT_KEYS = {
    "build_rounds", "conflict_rounds", "followups_per_ticket", "followup_depth",
    "max_diff_chars", "crash_claims", "limit_waits",
    "subtickets_per_split", "split_depth", "auto_input_tokens", "tickets_per_plan",
}
_HARNESS_KEYS = {"max_handovers", "limit_cooldown_s", "max_turn_continuations", "watch_after_s"}
_SERVICE_KEYS = {"max_parallel", "event_days", "notify"}
_PIPELINE_KEYS = {"work", "research", "merge", "subdivide"}


class ConfigError(ValueError):
    """Invalid configuration. The message carries the offending TOML path."""


@dataclass(frozen=True)
class ProviderConfig(Mapping[str, Any]):
    harness: str = "native"
    kind: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    credentials: str | None = None
    session_header: str | None = None
    binary: str | None = None
    max_output_tokens: int | None = None
    supports_reasoning_effort: bool | None = None
    request_timeout_s: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def settings(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in (
            "harness", "kind", "base_url", "api_key_env", "credentials",
            "session_header", "binary", "max_output_tokens", "supports_reasoning_effort",
            "request_timeout_s",
        ):
            value = getattr(self, key)
            if value is not None:
                result[key] = value
        result.update(self.extra)
        return result

    def __getitem__(self, key: str) -> Any:
        return self.settings()[key]

    def __iter__(self):
        return iter(self.settings())

    def __len__(self) -> int:
        return len(self.settings())


@dataclass(frozen=True)
class HarnessConfig:
    max_handovers: int = 2
    limit_cooldown_s: int = 600
    max_turn_continuations: int = 2
    watch_after_s: int = 300


@dataclass(frozen=True)
class RoleConfig:
    models: tuple[ModelRef, ...]
    access: Access
    output: Output
    effort: str | None = None
    timeout_s: int = 3600
    max_turns: int = 150
    escalation: tuple[ModelRef, ...] = ()
    escalate_after: int = 2


@dataclass(frozen=True)
class SandboxConfig:
    mode: str
    network: bool
    extra_ro_paths: tuple[str, ...]
    command_timeout_s: int
    max_output_chars: int
    agent_command_timeout_s: int = 900


@dataclass(frozen=True)
class Limits:
    build_rounds: int = 3
    conflict_rounds: int = 2
    followups_per_ticket: int = 5
    followup_depth: int = 1
    max_diff_chars: int = 200000
    crash_claims: int = 3
    limit_waits: int = 24
    subtickets_per_split: int = 4
    split_depth: int = 2
    auto_input_tokens: int = 30_000_000
    tickets_per_plan: int = 20


@dataclass(frozen=True)
class GitConfig:
    integration_branch: str = "dev"


@dataclass(frozen=True)
class RepoConfig:
    checks: tuple[str, ...] = ()
    network: bool | None = None
    extra_ro_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceConfig:
    max_parallel: int = 2
    event_days: int = 30
    notify: bool = True


@dataclass(frozen=True)
class DefaultPipelines:
    work: str = "default"
    research: str = "research"
    merge: str = "devops"
    subdivide: str = "subdivide"


@dataclass(frozen=True)
class Config:
    providers: dict[str, ProviderConfig]
    harness: HarnessConfig
    harnesses: dict[str, str]
    roles: dict[str, RoleConfig]
    sandbox: SandboxConfig
    limits: Limits
    git: GitConfig
    repos: dict[str, RepoConfig]
    service: ServiceConfig
    default_pipelines: DefaultPipelines


@dataclass(frozen=True)
class SettingsSnapshot:
    """The settings.json view returned by settings.get of section 3.4."""
    values: dict[str, Any]
    defaults: dict[str, Any]
    pinned: tuple[str, ...]
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "values": copy.deepcopy(self.values),
            "defaults": copy.deepcopy(self.defaults),
            "pinned": list(self.pinned),
            "hash": self.hash,
        }


def _env_map(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _home(env: Mapping[str, str] | None) -> str:
    env = _env_map(env)
    return env.get("HOME") or os.path.expanduser("~")


def _expand_path(value: str, env: Mapping[str, str] | None) -> str:
    home = _home(env).rstrip("/") or "/"
    if value == "~":
        value = home
    elif value.startswith("~/"):
        value = home + value[1:]
    if not value.startswith("/"):
        value = os.path.abspath(value)
    return posixpath.normpath(value)


def expand_repo_path(value: str | Path, env: Mapping[str, str] | None = None) -> str:
    """Expand a leading ~ for the current user only. Other users' paths are rejected."""
    raw = os.fspath(value)
    if not raw or "\0" in raw:
        return raw
    home = _home(env).rstrip("/") or "/"
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home + raw[1:]
    if raw.startswith("~"):
        raise ValueError("only ~ and ~/... paths are supported")
    return raw


def _raw_state_dir(explicit: str | Path | None, env: Mapping[str, str] | None) -> str:
    env = _env_map(env)
    if explicit is not None:
        return str(explicit)
    if env.get("FACTORY_GRAPH_STATE"):
        return env["FACTORY_GRAPH_STATE"]
    xdg = env.get("XDG_STATE_HOME") or posixpath.join(_home(env), ".local", "state")
    return posixpath.join(xdg, "factory-graph")


def _raw_config_dir(env: Mapping[str, str] | None) -> str:
    env = _env_map(env)
    xdg = env.get("XDG_CONFIG_HOME") or posixpath.join(_home(env), ".config")
    return posixpath.join(xdg, "factory-graph")


def resolve_state_dir(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the state directory and create it with mode 0700."""
    path = Path(_expand_path(_raw_state_dir(explicit, env), env))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _check_config_target(path: Path) -> None:
    """A config file must be a regular file in a directory we may make private."""
    if path.exists():
        try:
            st = os.stat(path)
        except OSError as exc:
            raise ConfigError(f"config: cannot use {path}: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"config: not a regular file: {path}")
    parent = path.parent
    if not parent.exists():
        return
    try:
        st = os.stat(parent)
    except OSError as exc:
        raise ConfigError(f"config: cannot use directory {parent}: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"config: parent is not a directory: {parent}")
    if st.st_uid != os.geteuid():
        raise ConfigError(f"config: directory is not owned by the current user: {parent}")
    if st.st_mode & stat.S_ISVTX or st.st_mode & stat.S_IWOTH:
        raise ConfigError(f"config: directory is shared with other users: {parent}")
    if parent == parent.parent or os.path.ismount(parent):
        raise ConfigError(f"config: refusing to use the shared directory {parent} for config")


def resolve_config_path(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Explicit path, else $FACTORY_GRAPH_CONFIG, else the XDG config path."""
    env = _env_map(env)
    if explicit is not None:
        path = Path(_expand_path(str(explicit), env))
    elif env.get("FACTORY_GRAPH_CONFIG"):
        path = Path(_expand_path(env["FACTORY_GRAPH_CONFIG"], env))
    else:
        path = Path(_expand_path(posixpath.join(_raw_config_dir(env), "config.toml"), env))
    _check_config_target(path)
    return path


def resolve_settings_path(
    explicit: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """settings.json lives next to config.toml (the config dir by default)."""
    return resolve_config_path(explicit, env).parent / "settings.json"


config_path = resolve_config_path
state_dir = resolve_state_dir


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {key: copy.deepcopy(value) for key, value in base.items()}
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _type_name(value: Any) -> str:
    return type(value).__name__


def _err(path: str, message: str) -> None:
    raise ConfigError(f"{path}: {message}")


def _require_table(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _err(path, f"expected table, got {_type_name(value)}")
    return value


def _require_key(table: Mapping[str, Any], key: str, path: str) -> Any:
    full = _join(path, key)
    if key not in table:
        _err(full, "missing")
    return table[key]


def _expect_str(value: Any, path: str, *, non_empty: bool = True) -> str:
    if not isinstance(value, str):
        _err(path, f"expected string, got {_type_name(value)}")
    if non_empty and not value:
        _err(path, "must not be empty")
    return value


def _expect_int(value: Any, path: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        _err(path, f"expected integer, got {_type_name(value)}")
    if minimum is not None and value < minimum:
        _err(path, f"must be >= {minimum}")
    return value


def _expect_bool(value: Any, path: str) -> bool:
    if type(value) is not bool:
        _err(path, f"expected boolean, got {_type_name(value)}")
    return value


def _expect_str_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list):
        _err(path, f"expected list of strings, got {_type_name(value)}")
    return [_expect_str(item, f"{path}[{index}]") for index, item in enumerate(value)]


def _reject_unknown(table: Mapping[str, Any], allowed: set[str], path: str) -> None:
    for key in table:
        if key not in allowed:
            _err(_join(path, key), "unknown key")


def _restricted_paths(env: Mapping[str, str] | None) -> tuple[str, list[str]]:
    env_map = _env_map(env)
    home = _expand_path("~", env_map)
    restricted: list[str] = [
        _expand_path(_raw_state_dir(None, env_map), env_map),
        _expand_path(_raw_config_dir(env_map), env_map),
    ]
    configured = env_map.get("FACTORY_GRAPH_CONFIG")
    if configured:
        restricted.append(str(Path(_expand_path(configured, env_map)).parent))
    runtime = env_map.get("XDG_RUNTIME_DIR")
    if runtime:
        restricted.append(_expand_path(runtime, env_map))
    return home, restricted


def _is_same_or_ancestor(path: str, target: str) -> bool:
    path = path.rstrip("/") or "/"
    target = target.rstrip("/") or "/"
    if path == "/":
        return True
    if path == target:
        return True
    return target.startswith(path + "/")


def _overlaps(path: str, target: str) -> bool:
    return _is_same_or_ancestor(path, target) or _is_same_or_ancestor(target, path)


def _validate_extra_ro_paths(
    paths: list[str], path: str, env: Mapping[str, str] | None,
) -> tuple[str, ...]:
    home, restricted = _restricted_paths(env)
    home_real = os.path.realpath(home)
    restricted_real = [(target, os.path.realpath(target)) for target in restricted]
    for index, raw in enumerate(paths):
        item_path = f"{path}[{index}]"
        if raw == "~" or raw.startswith("~/"):
            expanded = _expand_path(raw, env)
        else:
            if not raw.startswith("/"):
                _err(item_path, "must be an absolute path")
            expanded = _expand_path(raw, env)
        real = os.path.realpath(expanded)
        if real == "/" or _is_same_or_ancestor(real, home_real):
            _err(
                item_path,
                "must not equal or contain the home directory, the config directory, "
                "the state directory, the runtime directory or /",
            )
        for target, target_real in restricted_real:
            if _overlaps(real, target_real):
                _err(
                    item_path,
                    "must not equal, contain or be inside the config directory, "
                    "the state directory or the runtime directory",
                )
    return tuple(paths)


def _parse_harnesses(value: Any) -> dict[str, str]:
    table = _require_table(value, "harnesses")
    result: dict[str, str] = {}
    for name, raw in table.items():
        path = _join("harnesses", name)
        if not isinstance(name, str) or not name:
            _err(path, "invalid harness name")
        spec = _expect_str(raw, path)
        if spec.count(":") != 1:
            _err(path, "expected 'module:factory'")
        module, factory = spec.split(":")
        if not module or not factory:
            _err(path, "expected 'module:factory'")
        result[name] = spec
    return result


def _parse_providers(value: Any, harnesses: Mapping[str, str]) -> dict[str, ProviderConfig]:
    table = _require_table(value, "providers")
    result: dict[str, ProviderConfig] = {}
    for name, raw in table.items():
        path = _join("providers", name)
        entry = _require_table(raw, path)
        harness = _expect_str(entry.get("harness", "native"), _join(path, "harness"))
        if harness not in harnesses:
            _err(_join(path, "harness"), f"unknown harness '{harness}'")
        if harness == "claude-code":
            result[name] = _parse_claude_code_provider(entry, path, harness)
        elif harness == "native":
            result[name] = _parse_native_provider(entry, path, harness)
        else:
            result[name] = _parse_custom_provider(entry, path, harness)
    return result


def _parse_custom_provider(
    entry: Mapping[str, Any], path: str, harness: str,
) -> ProviderConfig:
    api_key_env = None
    if "api_key_env" in entry:
        api_key_env = _expect_str(
            entry["api_key_env"], _join(path, "api_key_env"),
        )
    extra = copy.deepcopy(dict(entry))
    return ProviderConfig(harness=harness, api_key_env=api_key_env, extra=extra)


def _parse_claude_code_provider(
    entry: Mapping[str, Any], path: str, harness: str,
) -> ProviderConfig:
    allowed = {"harness", "binary"}
    forbidden = {
        "kind", "base_url", "api_key_env", "credentials", "session_header",
        "max_output_tokens", "supports_reasoning_effort", "request_timeout_s",
    }
    for key in entry:
        if key in allowed:
            continue
        if key in forbidden:
            _err(_join(path, key), "not allowed for provider with the 'claude-code' harness")
        _err(_join(path, key), "unknown key")
    binary = None
    if "binary" in entry:
        binary = _expect_str(entry["binary"], _join(path, "binary"))
    return ProviderConfig(harness=harness, binary=binary)


def _parse_native_provider(
    entry: Mapping[str, Any], path: str, harness: str,
) -> ProviderConfig:
    allowed = {
        "harness", "kind", "base_url", "api_key_env", "credentials",
        "session_header", "max_output_tokens", "supports_reasoning_effort", "request_timeout_s",
    }
    for key in entry:
        if key in allowed:
            continue
        if key == "binary":
            _err(_join(path, key), "only allowed for provider with the 'claude-code' harness")
        _err(_join(path, key), "unknown key")
    kind = _expect_str(_require_key(entry, "kind", path), _join(path, "kind"))
    if kind not in ("anthropic", "openai"):
        _err(_join(path, "kind"), f"unknown provider kind '{kind}'")
    fields: dict[str, str | None] = {}
    for key in ("base_url", "api_key_env", "credentials", "session_header"):
        fields[key] = (
            _expect_str(entry[key], _join(path, key)) if key in entry else None
        )
    credentials = fields["credentials"]
    if credentials is not None and credentials != "sdk":
        _err(_join(path, "credentials"), "only 'sdk' is supported")
    if not fields["api_key_env"] and credentials is None:
        _err(path, "requires api_key_env or credentials")
    if credentials == "sdk":
        fields["api_key_env"] = None
    max_output_tokens = None
    if "max_output_tokens" in entry:
        max_output_tokens = _expect_int(
            entry["max_output_tokens"], _join(path, "max_output_tokens"), minimum=1,
        )
    request_timeout_s = None
    if "request_timeout_s" in entry:
        request_timeout_s = _expect_int(
            entry["request_timeout_s"], _join(path, "request_timeout_s"), minimum=1,
        )
    supports_reasoning_effort = None
    if "supports_reasoning_effort" in entry:
        key_path = _join(path, "supports_reasoning_effort")
        if kind != "openai":
            _err(key_path, "only allowed for providers of kind 'openai'")
        supports_reasoning_effort = _expect_bool(entry["supports_reasoning_effort"], key_path)
    return ProviderConfig(
        harness=harness, kind=kind, max_output_tokens=max_output_tokens,
        supports_reasoning_effort=supports_reasoning_effort,
        request_timeout_s=request_timeout_s, **fields,
    )


def _parse_harness(value: Any) -> HarnessConfig:
    table = _require_table(value, "harness")
    _reject_unknown(table, set(_HARNESS_KEYS), "harness")
    max_handovers = _expect_int(
        _require_key(table, "max_handovers", "harness"), "harness.max_handovers", minimum=0,
    )
    cooldown = _expect_int(
        _require_key(table, "limit_cooldown_s", "harness"), "harness.limit_cooldown_s", minimum=0,
    )
    max_turn_continuations = _expect_int(
        _require_key(table, "max_turn_continuations", "harness"),
        "harness.max_turn_continuations", minimum=0,
    )
    return HarnessConfig(
        max_handovers=max_handovers,
        limit_cooldown_s=cooldown,
        max_turn_continuations=max_turn_continuations,
        watch_after_s=_expect_int(
            _require_key(table, "watch_after_s", "harness"), "harness.watch_after_s", minimum=0,
        ),
    )


def _parse_model_ref(value: Any, path: str, providers: Mapping[str, ProviderConfig]) -> ModelRef:
    text = _expect_str(value, path)
    if "/" not in text:
        _err(path, "expected '<provider>/<model id>'")
    provider, _, model = text.partition("/")
    if not provider or not model:
        _err(path, "expected '<provider>/<model id>'")
    if provider not in providers:
        _err(path, f"provider '{provider}' is not defined in [providers]")
    return ModelRef(provider=provider, model=model)


def _parse_role(
    name: str,
    value: Any,
    providers: Mapping[str, ProviderConfig],
    harnesses: Mapping[str, str],
) -> RoleConfig:
    path = _join("roles", name)
    table = _require_table(value, path)
    allowed = {
        "models", "effort", "access", "timeout_s", "max_turns",
        "escalation", "escalate_after",
    }
    _reject_unknown(table, allowed, path)

    raw_models = _require_key(table, "models", path)
    models_path = _join(path, "models")
    if not isinstance(raw_models, list):
        _err(models_path, f"expected list, got {_type_name(raw_models)}")
    if not raw_models:
        _err(models_path, "must contain at least one model")
    models = tuple(
        _parse_model_ref(item, f"{models_path}[{index}]", providers)
        for index, item in enumerate(raw_models)
    )

    escalation: tuple[ModelRef, ...] = ()
    if "escalation" in table:
        escalation_path = _join(path, "escalation")
        raw_escalation = table["escalation"]
        if not isinstance(raw_escalation, list):
            _err(escalation_path, f"expected list, got {_type_name(raw_escalation)}")
        if len(raw_escalation) > 3:
            _err(escalation_path, "must contain at most 3 models")
        escalation = tuple(
            _parse_model_ref(item, f"{escalation_path}[{index}]", providers)
            for index, item in enumerate(raw_escalation)
        )
    escalate_after = 2
    if "escalate_after" in table:
        escalate_after = _expect_int(
            table["escalate_after"], _join(path, "escalate_after"), minimum=1,
        )
        if escalate_after > 5:
            _err(_join(path, "escalate_after"), "must be <= 5")

    access_path = _join(path, "access")
    raw_access = _expect_str(_require_key(table, "access", path), access_path)
    try:
        access = Access(raw_access)
    except ValueError:
        _err(access_path, f"unknown access '{raw_access}'")
    default_access = ROLE_DEFAULT_ACCESS[name]
    if _ACCESS_RANK[access] > _ACCESS_RANK[default_access]:
        _err(
            access_path,
            f"access '{access.value}' exceeds default '{default_access.value}' for role '{name}'",
        )

    effort = None
    if "effort" in table:
        effort = _expect_str(table["effort"], _join(path, "effort"))
    timeout_s = 3600
    if "timeout_s" in table:
        timeout_s = _expect_int(table["timeout_s"], _join(path, "timeout_s"), minimum=1)
    max_turns = 150
    if "max_turns" in table:
        max_turns = _expect_int(table["max_turns"], _join(path, "max_turns"), minimum=1)

    return RoleConfig(
        models=models,
        access=access,
        output=ROLE_OUTPUT[name],
        effort=effort,
        timeout_s=timeout_s,
        max_turns=max_turns,
        escalation=escalation,
        escalate_after=escalate_after,
    )


def _parse_roles(
    value: Any,
    providers: Mapping[str, ProviderConfig],
    harnesses: Mapping[str, str],
) -> dict[str, RoleConfig]:
    table = _require_table(value, "roles")
    for name in table:
        if name not in ROLES:
            _err(_join("roles", name), "unknown role")
    result: dict[str, RoleConfig] = {}
    for name in ROLES:
        if name not in table:
            _err(_join("roles", name), "missing role")
        result[name] = _parse_role(name, table[name], providers, harnesses)
    return result


def _parse_sandbox(value: Any, env: Mapping[str, str] | None) -> SandboxConfig:
    table = _require_table(value, "sandbox")
    allowed = {
        "mode", "network", "extra_ro_paths", "command_timeout_s", "max_output_chars", "agent_command_timeout_s",
    }
    _reject_unknown(table, allowed, "sandbox")
    mode = _expect_str(_require_key(table, "mode", "sandbox"), "sandbox.mode")
    if mode not in ("required", "off"):
        _err("sandbox.mode", f"expected 'required' or 'off', got '{mode}'")
    network = _expect_bool(_require_key(table, "network", "sandbox"), "sandbox.network")
    raw_paths = _expect_str_list(
        _require_key(table, "extra_ro_paths", "sandbox"), "sandbox.extra_ro_paths",
    )
    extra_ro_paths = _validate_extra_ro_paths(raw_paths, "sandbox.extra_ro_paths", env)
    timeout = _expect_int(
        _require_key(table, "command_timeout_s", "sandbox"),
        "sandbox.command_timeout_s", minimum=1,
    )
    max_output = _expect_int(
        _require_key(table, "max_output_chars", "sandbox"),
        "sandbox.max_output_chars", minimum=1,
    )
    agent_timeout = _expect_int(
        _require_key(table, "agent_command_timeout_s", "sandbox"),
        "sandbox.agent_command_timeout_s", minimum=1,
    )
    return SandboxConfig(
        mode=mode,
        network=network,
        extra_ro_paths=extra_ro_paths,
        command_timeout_s=timeout,
        max_output_chars=max_output,
        agent_command_timeout_s=agent_timeout,
    )


def _parse_limits(value: Any) -> Limits:
    table = _require_table(value, "limits")
    allowed = {
        "build_rounds", "conflict_rounds", "followups_per_ticket", "followup_depth",
        "max_diff_chars", "crash_claims", "limit_waits",
        "subtickets_per_split", "split_depth", "auto_input_tokens", "tickets_per_plan",
    }
    _reject_unknown(table, allowed, "limits")
    return Limits(
        build_rounds=_expect_int(
            _require_key(table, "build_rounds", "limits"), "limits.build_rounds", minimum=1,
        ),
        conflict_rounds=_expect_int(
            _require_key(table, "conflict_rounds", "limits"), "limits.conflict_rounds", minimum=0,
        ),
        followups_per_ticket=_expect_int(
            _require_key(table, "followups_per_ticket", "limits"),
            "limits.followups_per_ticket", minimum=0,
        ),
        followup_depth=_expect_int(
            _require_key(table, "followup_depth", "limits"),
            "limits.followup_depth", minimum=0,
        ),
        max_diff_chars=_expect_int(
            _require_key(table, "max_diff_chars", "limits"),
            "limits.max_diff_chars", minimum=0,
        ),
        crash_claims=_expect_int(
            _require_key(table, "crash_claims", "limits"),
            "limits.crash_claims", minimum=0,
        ),
        limit_waits=_expect_int(
            _require_key(table, "limit_waits", "limits"),
            "limits.limit_waits", minimum=0,
        ),
        subtickets_per_split=_expect_int(
            _require_key(table, "subtickets_per_split", "limits"),
            "limits.subtickets_per_split", minimum=0,
        ),
        split_depth=_expect_int(
            _require_key(table, "split_depth", "limits"),
            "limits.split_depth", minimum=0,
        ),
        auto_input_tokens=_expect_int(
            _require_key(table, "auto_input_tokens", "limits"),
            "limits.auto_input_tokens", minimum=0,
        ),
        tickets_per_plan=_expect_int(
            _require_key(table, "tickets_per_plan", "limits"),
            "limits.tickets_per_plan", minimum=1,
        ),
    )


def _parse_git(value: Any) -> GitConfig:
    table = _require_table(value, "git")
    _reject_unknown(table, {"integration_branch"}, "git")
    branch = _expect_str(
        _require_key(table, "integration_branch", "git"), "git.integration_branch",
    )
    if any(char.isspace() for char in branch):
        _err("git.integration_branch", "must not contain whitespace")
    return GitConfig(integration_branch=branch)


def _parse_service(value: Any) -> ServiceConfig:
    table = _require_table(value, "service")
    _reject_unknown(table, _SERVICE_KEYS, "service")
    return ServiceConfig(
        max_parallel=_expect_int(
            _require_key(table, "max_parallel", "service"),
            "service.max_parallel", minimum=1,
        ),
        event_days=_expect_int(
            _require_key(table, "event_days", "service"),
            "service.event_days", minimum=1,
        ),
        notify=_expect_bool(
            _require_key(table, "notify", "service"), "service.notify",
        ),
    )


def _parse_default_pipelines(value: Any) -> DefaultPipelines:
    table = _require_table(value, "default_pipelines")
    _reject_unknown(table, _PIPELINE_KEYS, "default_pipelines")
    values = {
        key: _expect_str(
            _require_key(table, key, "default_pipelines"),
            _join("default_pipelines", key),
        )
        for key in ("work", "research", "merge", "subdivide")
    }
    return DefaultPipelines(**values)


def _parse_repo(key: str, value: Any, env: Mapping[str, str] | None) -> RepoConfig:
    path = _join("repos", key)
    if not key.startswith("/"):
        _err(path, "repository path must be absolute")
    table = _require_table(value, path)
    allowed = {"checks", "network", "extra_ro_paths"}
    _reject_unknown(table, allowed, path)
    checks: tuple[str, ...] = ()
    if "checks" in table:
        checks = tuple(_expect_str_list(table["checks"], _join(path, "checks")))
    network: bool | None = None
    if "network" in table:
        network = _expect_bool(table["network"], _join(path, "network"))
    extra_ro_paths: tuple[str, ...] = ()
    if "extra_ro_paths" in table:
        raw_paths = _expect_str_list(table["extra_ro_paths"], _join(path, "extra_ro_paths"))
        extra_ro_paths = _validate_extra_ro_paths(
            raw_paths, _join(path, "extra_ro_paths"), env,
        )
    return RepoConfig(checks=checks, network=network, extra_ro_paths=extra_ro_paths)


def _parse_repos(value: Any, env: Mapping[str, str] | None) -> dict[str, RepoConfig]:
    table = _require_table(value, "repos")
    return {key: _parse_repo(key, raw, env) for key, raw in table.items()}


def _build_config(data: Mapping[str, Any], env: Mapping[str, str] | None = None) -> Config:
    root = _require_table(dict(data), "config")
    for key in root:
        if key not in _TOP_LEVEL:
            _err(key, "unknown key")
    for key in _TOP_LEVEL:
        if key not in root:
            _err(key, "missing table")
    harnesses = _parse_harnesses(root["harnesses"])
    providers = _parse_providers(root["providers"], harnesses)
    roles = _parse_roles(root["roles"], providers, harnesses)
    return Config(
        providers=providers,
        harness=_parse_harness(root["harness"]),
        harnesses=harnesses,
        roles=roles,
        sandbox=_parse_sandbox(root["sandbox"], env),
        limits=_parse_limits(root["limits"]),
        git=_parse_git(root["git"]),
        repos=_parse_repos(root["repos"], env),
        service=_parse_service(root["service"]),
        default_pipelines=_parse_default_pipelines(root["default_pipelines"]),
    )


def _defaults_data() -> dict[str, Any]:
    text = resources.files("factory_graph").joinpath("defaults.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)


def _validate_settings_shape(data: Any, prefix: str = "settings") -> None:
    table = _require_table(data, prefix)
    for key, raw in table.items():
        path = _join(prefix, key)
        if key not in _SETTINGS_SECTIONS:
            _err(path, "unknown key")
        section = _require_table(raw, path)
        if key == "providers":
            for name, entry in section.items():
                _require_table(entry, _join(path, name))
        elif key == "sandbox":
            for name in section:
                if name == "mode":
                    _err(_join(path, name), "not settable in settings.json")
                if name not in _SANDBOX_SETTINGS:
                    _err(_join(path, name), "unknown key")
        else:
            allowed = {
                "harness": _HARNESS_KEYS,
                "limits": _LIMIT_KEYS,
                "service": _SERVICE_KEYS,
                "default_pipelines": _PIPELINE_KEYS,
            }[key]
            _reject_unknown(section, allowed, path)


def _load_settings_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"settings: cannot read {path}: {exc}") from exc
    _validate_settings_shape(data)
    return data


@dataclass(frozen=True)
class _Layers:
    defaults: dict[str, Any]
    settings: dict[str, Any]
    user: dict[str, Any]
    merged: dict[str, Any]


def _load_layers(
    path: str | Path | None, env: Mapping[str, str],
) -> _Layers:
    explicit = path is not None or bool(env.get("FACTORY_GRAPH_CONFIG"))
    config_file = resolve_config_path(path, env)
    settings_file = resolve_settings_path(path, env)
    defaults = _defaults_data()
    settings_data = _load_settings_file(settings_file)
    merged = _deep_merge(defaults, settings_data)
    user_data: dict[str, Any] = {}
    if config_file.exists():
        try:
            user_data = tomllib.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ConfigError(f"config: cannot read {config_file}: {exc}") from exc
        merged = _deep_merge(merged, user_data)
    elif explicit:
        raise ConfigError(f"config: file not found: {config_file}")
    if "providers" in merged:
        _require_table(merged["providers"], "providers")
    return _Layers(
        defaults=defaults, settings=settings_data, user=user_data, merged=merged,
    )


def _load_validated(
    path: str | Path | None, env: Mapping[str, str],
) -> tuple[Config, _Layers]:
    layers = _load_layers(path, env)
    return _build_config(layers.merged, env), layers


def load(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Load defaults, settings.json, the user file and validate strictly."""
    env_map = _env_map(env)
    config, _layers = _load_validated(path, env_map)
    return config


def check_settings(
    candidate: Mapping[str, Any], path: str | Path | None = None, env: Mapping[str, str] | None = None,
) -> Config:
    """The configuration there would be with `candidate` as settings.json. Raises ConfigError."""
    env_map = _env_map(env)
    _validate_settings_shape(candidate)
    layers = _load_layers(path, env_map)
    return _build_config(_deep_merge(_deep_merge(layers.defaults, candidate), layers.user), env_map)


def read_settings_file(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """settings.json as it is, validated."""
    return copy.deepcopy(_load_settings_file(resolve_settings_path(path, _env_map(env))))


def defaults() -> Config:
    """What defaults.toml alone gives, whatever the user configured."""
    return _build_config(_defaults_data(), {})


def _settings_subset(data: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: copy.deepcopy(data[key])
        for key in (
            "providers", "harness", "limits", "sandbox", "service", "default_pipelines",
        )
        if key in data
    }


def _flatten_paths(value: Mapping[str, Any], prefix: str) -> list[str]:
    result: list[str] = []
    for key, item in value.items():
        path = _join(prefix, key)
        if isinstance(item, Mapping) and item:
            result.extend(_flatten_paths(item, path))
        else:
            result.append(path)
    return result


def _pinned_paths(user_data: Mapping[str, Any]) -> tuple[str, ...]:
    paths: set[str] = set()
    for key in _SETTINGS_SECTIONS:
        item = user_data.get(key)
        if isinstance(item, Mapping):
            paths.update(_flatten_paths(item, key))
        elif key in user_data:
            paths.add(key)
    return tuple(sorted(paths))


def _settings_hash(
    values: Mapping[str, Any], defaults: Mapping[str, Any], pinned: tuple[str, ...],
) -> str:
    payload = json.dumps(
        {"values": values, "defaults": defaults, "pinned": list(pinned)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_settings(
    path: str | Path | None = None, env: Mapping[str, str] | None = None,
) -> SettingsSnapshot:
    """The layered settings view: defaults.toml < settings.json < config.toml."""
    env_map = _env_map(env)
    _config, layers = _load_validated(path, env_map)
    values = _settings_subset(layers.merged)
    defaults = _settings_subset(layers.defaults)
    pinned = _pinned_paths(layers.user)
    return SettingsSnapshot(
        values=values,
        defaults=defaults,
        pinned=pinned,
        hash=_settings_hash(values, defaults, pinned),
    )


def _prompt_text(name: str) -> str:
    return resources.files("factory_graph").joinpath("prompts", f"{name}.md").read_text(
        encoding="utf-8",
    )


def load_contract() -> str:
    return _prompt_text("contract")


def advice_prompt() -> str:
    return load_contract().rstrip() + "\n\n" + _prompt_text("advise").lstrip()


def load_prompt(role: str) -> str:
    """Return the trusted team contract plus the role prompt."""
    if role == "contract":
        return load_contract()
    if role not in ROLES:
        raise ValueError(f"unknown role: {role}")
    return load_contract().rstrip() + "\n\n" + _prompt_text(role).lstrip()
