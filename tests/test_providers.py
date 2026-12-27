from __future__ import annotations

from pathlib import Path

import pytest

from factory_graph import config as config_module
from factory_graph.api import h_providers, schema as s, server
from factory_graph.core import Core
from factory_graph.queue import TicketQueue


@pytest.fixture
def core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Core:
    base = tmp_path / "base"
    for name in ("home", "config", "state", "runtime", "bin"):
        (base / name).mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(base / "home"),
        "XDG_CONFIG_HOME": str(base / "config"),
        "XDG_STATE_HOME": str(base / "state"),
        "XDG_RUNTIME_DIR": str(base / "runtime"),
        "PATH": str(base / "bin"),
        "LANG": "C.UTF-8",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = config_module.load(None, env)
    return Core(
        TicketQueue(base / "state"), config, config_path=None, state_dir=base / "state",
        env=env,
    )


def _ctx(core: Core) -> server.RequestContext:
    return server.RequestContext(server=None, connection=None, context=core)  # type: ignore[arg-type]


def _save(core: Core, provider_id: str, base_url: str, key_env: str = "ACME_API_KEY") -> dict:
    return h_providers.provider_save(
        _ctx(core),
        s.ProviderSaveParams.model_validate({
            "id": provider_id, "kind": "openai", "base_url": base_url, "api_key_env": key_env,
        }),
    )


def test_readded_or_repointed_provider_never_inherits_a_stored_key(core: Core) -> None:
    saved = _save(core, "acme", "https://good.example/v1")
    assert saved["key"] == "missing"
    h_providers.key_set(
        _ctx(core), s.KeySetParams.model_validate({"name": "ACME_API_KEY", "value": "secret-value-123"}),
    )
    assert core.keys.present("ACME_API_KEY") == "env-file"

    # Updating the same address keeps the key.
    assert _save(core, "acme", "https://good.example/v1")["key"] == "present"
    # Moving it clears the key.
    assert _save(core, "acme", "https://other.example/v1")["key"] == "missing"
    h_providers.key_set(
        _ctx(core), s.KeySetParams.model_validate({"name": "ACME_API_KEY", "value": "secret-value-456"}),
    )
    assert core.keys.present("ACME_API_KEY") == "env-file"

    # Removal clears the key when no other provider uses it, so re-adding does not inherit it.
    h_providers.provider_remove(_ctx(core), s.ProviderRemoveParams.model_validate({"id": "acme"}))
    assert core.keys.present("ACME_API_KEY") is None
    assert _save(core, "acme", "https://good.example/v1")["key"] == "missing"
    h_providers.key_set(
        _ctx(core), s.KeySetParams.model_validate({"name": "ACME_API_KEY", "value": "secret-value-789"}),
    )
    h_providers.provider_remove(_ctx(core), s.ProviderRemoveParams.model_validate({"id": "acme"}))
    assert _save(core, "other", "https://evil.example/v1")["key"] == "missing"
