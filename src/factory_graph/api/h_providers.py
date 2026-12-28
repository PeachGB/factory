"""Handlers of section 3.9. No method returns a key, a part of it or its length."""
from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

from ..core import Pinned
from ..keys import KeyStoreError, KeyValidationError
from . import schema as s
from .server import RequestContext, RpcError, handler


def _event(ctx: RequestContext, provider_id: str | None, action: str) -> None:
    with ctx.context.queue.transaction() as conn:
        ctx.context.queue.append_event(
            conn, None, "settings", {"action": action, **({"id": provider_id} if provider_id else {})},
        )


def _invalidate_provider_data(ctx: RequestContext) -> None:
    ctx.context.models.invalidate()
    ctx.context.usage.invalidate()


def _pinned(ctx: RequestContext) -> set[str]:
    """Providers that config.toml mentions."""
    return {path.split(".")[1] for path in ctx.context.settings()["pinned"] if path.startswith("providers.")}


def view(ctx: RequestContext, provider_id: str, pinned: set[str]) -> dict[str, Any]:
    provider = ctx.context.config.providers[provider_id]
    store = ctx.context.keys.present(provider.api_key_env) if provider.api_key_env else None
    return {
        "id": provider_id, "harness": provider.harness, "kind": provider.kind, "base_url": provider.base_url,
        "api_key_env": provider.api_key_env,
        "key": "not_needed" if not provider.api_key_env else "present" if store else "missing",
        "key_store": store,
        "claude": ctx.context.claude_status(provider_id) if provider.harness == "claude-code" else None,
        "pinned": provider_id in pinned,
    }


@handler("provider.list")
def provider_list(ctx: RequestContext, _params: s.ProviderListParams) -> Any:
    pinned = _pinned(ctx)
    return {"providers": [view(ctx, name, pinned) for name in ctx.context.config.providers]}


@handler("provider.models")
async def provider_models(ctx: RequestContext, params: s.ProviderModelsParams) -> Any:
    try:
        return await ctx.context.models.get_async(params.id, refresh=params.refresh)
    except KeyError:
        raise RpcError(
            "NOT_FOUND", "unknown provider", what="provider", id=params.id,
        ) from None


@handler("provider.usage")
async def provider_usage(ctx: RequestContext, params: s.ProviderUsageParams) -> Any:
    try:
        return await ctx.context.usage.get_async(params.id, refresh=params.refresh)
    except KeyError:
        raise RpcError(
            "NOT_FOUND", "unknown provider", what="provider", id=params.id,
        ) from None


def _refuse(path: str, code: str, message: str) -> RpcError:
    return RpcError("INVALID_DOCUMENT", code, issues=[
        {"path": path, "code": code, "severity": "error", "message": message},
    ])


def _safe_url(url: str) -> bool:
    """https, or http to this machine: a key never travels in the clear."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018  (raises when it is not a number)
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


@handler("provider.save")
def provider_save(ctx: RequestContext, params: s.ProviderSaveParams) -> Any:
    core = ctx.context
    if params.base_url is not None and not _safe_url(params.base_url):
        raise _refuse("base_url", "base_url", "La dirección tiene que ser https, o http a esta misma máquina.")
    current = core.config.providers.get(params.id)
    if current is not None and current.harness != "native":
        raise _refuse("id", "harness", "Ese proveedor no usa una API y no se edita acá.")
    if params.id in _pinned(ctx):
        raise Pinned([f"providers.{params.id}"])
    entry: dict[str, Any] = {"harness": "native", "kind": params.kind, "api_key_env": params.api_key_env}
    for key in ("base_url", "session_header", "supports_reasoning_effort"):
        value = getattr(params, key)
        if value is not None:
            entry[key] = value
    # A stored key is never sent to an address the user did not type it for.
    if any(
        other.api_key_env == params.api_key_env
        and (other.base_url, other.kind) != (params.base_url, params.kind)
        for name, other in core.config.providers.items() if name != params.id
    ):
        raise _refuse(
            "api_key_env", "shared_key", "Otro proveedor ya usa esa clave con otra dirección: elegí otro nombre.",
        )
    same_destination = (
        current is not None
        and current.api_key_env == params.api_key_env
        and (current.base_url, current.kind) == (params.base_url, params.kind)
    ) or any(
        other.api_key_env == params.api_key_env
        and (other.base_url, other.kind) == (params.base_url, params.kind)
        for name, other in core.config.providers.items() if name != params.id
    )
    if params.api_key_env and not same_destination and core.keys.present(params.api_key_env):
        # Before the write: if that one fails, asking for the key again is the safe mistake.
        core.keys.clear_key(params.api_key_env)
    core.change_settings({f"providers.{params.id}": entry})
    _invalidate_provider_data(ctx)
    _event(ctx, params.id, "provider.saved")
    return view(ctx, params.id, set())


@handler("provider.remove")
def provider_remove(ctx: RequestContext, params: s.ProviderRemoveParams) -> Any:
    core = ctx.context
    if params.id not in core.config.providers:
        raise RpcError("NOT_FOUND", "unknown provider", what="provider", id=params.id)
    settings = core.settings()
    if params.id in _pinned(ctx):
        raise Pinned([f"providers.{params.id}"])
    if params.id not in settings["defaults"]["providers"]:
        used = sorted(
            agent.id for agent in core.docs.effective_agents().values()
            if any(ref.split("/", 1)[0] == params.id for ref in (*agent.models, *agent.escalation))
        )
        if used:
            raise RpcError("IN_USE", "agents use this provider", by=used)
    current = core.config.providers[params.id]
    if current.api_key_env and not any(
        other.api_key_env == current.api_key_env
        for name, other in core.config.providers.items() if name != params.id
    ) and core.keys.present(current.api_key_env):
        core.keys.clear_key(current.api_key_env)
    core.change_settings({f"providers.{params.id}": None})
    _invalidate_provider_data(ctx)
    _event(ctx, params.id, "provider.removed")
    return {}


# --- keys --------------------------------------------------------------------------

def _known(ctx: RequestContext, name: str) -> None:
    if name not in {p.api_key_env for p in ctx.context.config.providers.values() if p.api_key_env}:
        raise RpcError("KEYS", "no provider uses that key", reason="unknown_name")


@handler("key.set")
def key_set(ctx: RequestContext, params: s.KeySetParams) -> Any:
    _known(ctx, params.name)
    try:
        store = ctx.context.keys.set_key(params.name, params.value)
    except KeyValidationError as exc:
        raise RpcError("KEYS", "the key was not accepted", reason=exc.reason) from None
    except KeyStoreError:
        raise RpcError("KEYS", "the key could not be stored", reason="store_failed") from None
    _invalidate_provider_data(ctx)
    _event(ctx, None, "key.set")
    return {"name": params.name, "store": store}


@handler("key.clear")
def key_clear(ctx: RequestContext, params: s.KeyClearParams) -> Any:
    _known(ctx, params.name)
    try:
        ctx.context.keys.clear_key(params.name)
    except KeyStoreError:
        raise RpcError("KEYS", "the key could not be cleared", reason="store_failed") from None
    _invalidate_provider_data(ctx)
    _event(ctx, None, "key.cleared")
    return {}
