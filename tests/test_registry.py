from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from factory_graph.config import ProviderConfig
from factory_graph.contracts import (
    Access,
    Checks,
    DiffResult,
    Harness,
    HarnessDeps,
    ModelRef,
    Output,
    RoleRequest,
    RoleResult,
    Status,
)
from factory_graph.harness.registry import (
    RegistryError,
    build_harnesses,
    harness_for_provider,
    load_factory,
    load_harness,
)


def _fake_deps(tmp_path: Path) -> HarnessDeps:
    return HarnessDeps(
        state_dir=tmp_path,
        secret=lambda name: None,
        redact=lambda text: text,
        diff=lambda cwd, path: DiffResult(files=(), text=""),
        checks=cast(Checks, object()),
    )


def _write_temp_module(tmp_path: Path) -> tuple[str, str]:
    module_name = "registry_temp_" + re.sub(
        r"[^A-Za-z0-9_]", "_", tmp_path.name,
    )
    source = '''
from factory_graph.contracts import Capabilities, RoleResult, Status


class TempHarness:
    name = "temp"

    def __init__(self, provider, settings, deps):
        self.provider = provider
        self.settings = dict(settings)
        self.deps = deps
        self.requests = []

    def capabilities(self):
        return Capabilities(
            enforces_access=True, sandboxed=False, resume=True, usage=False,
        )

    def run(self, request):
        self.requests.append(request)
        return RoleResult(
            status=Status.OK,
            text="temp",
            session_id=request.session_id,
            model=request.model.model,
        )


def create(provider, settings, deps):
    return TempHarness(provider, settings, deps)


class OnlyRun:
    name = "only-run"

    def run(self, request):
        raise AssertionError("not called")


def returns_object(provider, settings, deps):
    return object()


def returns_only_run(provider, settings, deps):
    return OnlyRun()


def returns_class(provider, settings, deps):
    return TempHarness


def raises_error(provider, settings, deps):
    raise RuntimeError("factory exploded")


not_callable = object()
'''
    path = tmp_path / f"{module_name}.py"
    path.write_text(source, encoding="utf-8")
    return module_name, f"{module_name}:create"


def test_adds_a_new_harness_from_a_temp_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    module_name, spec = _write_temp_module(tmp_path)
    try:
        factory = load_factory(spec)
        assert callable(factory)
        deps = _fake_deps(tmp_path)
        settings = {"kind": "anthropic", "api_key_env": "KEY", "harness": "temp"}
        harness = load_harness(spec, "demo-provider", settings, deps)
        assert isinstance(harness, Harness)
        assert harness.name == "temp"
        assert harness.provider == "demo-provider"
        assert harness.settings == settings
        assert harness.deps is deps
        caps = harness.capabilities()
        assert caps.enforces_access is True
        assert caps.sandboxed is False
        assert caps.usage is False

        request = RoleRequest(
            ticket_id="t-1",
            role="build",
            instructions="SYSTEM",
            task="TASK",
            cwd=tmp_path,
            access=Access.WRITE,
            output=Output.REPORT,
            session_id="s-1",
            model=ModelRef("demo-provider", "m-1"),
        )
        result = harness.run(request)
        assert result == RoleResult(
            status=Status.OK,
            text="temp",
            session_id="s-1",
            model="m-1",
        )
    finally:
        sys.modules.pop(module_name, None)


def test_harness_for_provider_and_build_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    module_name, spec = _write_temp_module(tmp_path)
    try:
        config = SimpleNamespace(
            providers={
                "p1": ProviderConfig(
                    harness="temp", kind="anthropic", api_key_env="K1",
                ),
                "p2": ProviderConfig(
                    harness="temp", kind="openai", base_url="https://x.invalid",
                    session_header="x-sess",
                ),
            },
            harnesses={"temp": spec},
        )
        deps = _fake_deps(tmp_path)

        harness = harness_for_provider(config, "p1", deps)
        assert isinstance(harness, Harness)
        assert harness.provider == "p1"
        assert harness.settings["kind"] == "anthropic"
        assert harness.settings["api_key_env"] == "K1"
        assert harness.settings["harness"] == "temp"

        built = build_harnesses(config, deps)
        assert set(built) == {"p1", "p2"}
        assert built["p2"].settings["kind"] == "openai"
        assert built["p2"].settings["session_header"] == "x-sess"
        assert built["p1"] is not harness

        with pytest.raises(RegistryError, match="unknown provider"):
            harness_for_provider(config, "missing", deps)
        with pytest.raises(RegistryError, match="unknown harness"):
            harness_for_provider(
                SimpleNamespace(
                    providers={"p": ProviderConfig(harness="nope", kind="openai")},
                    harnesses={"temp": spec},
                ),
                "p", deps,
            )
    finally:
        sys.modules.pop(module_name, None)


@pytest.mark.parametrize(
    "spec",
    ["", "no_colon", "a:b:c", ":create", "module:"],
)
def test_bad_specs_raise_clear_errors(spec: str) -> None:
    with pytest.raises(RegistryError, match="module:factory"):
        load_factory(spec)


def test_bad_module_and_attribute_errors(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="no_such_module_for_registry"):
        load_factory("no_such_module_for_registry:create")

    module_name, _ = _write_temp_module(tmp_path)
    # The temporary directory is not on sys.path here; importing it still fails
    # until the test adds it, which is covered separately. Use a known module
    # with a missing attribute instead.
    with pytest.raises(RegistryError, match="collections"):
        load_factory("collections:no_such_attr")


def test_bad_attribute_on_temp_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    module_name, _ = _write_temp_module(tmp_path)
    try:
        with pytest.raises(RegistryError) as excinfo:
            load_factory(f"{module_name}:does_not_exist")
        message = str(excinfo.value)
        assert module_name in message
        assert "does_not_exist" in message
        assert "has no attribute" in message

        with pytest.raises(RegistryError, match="callable"):
            load_factory(f"{module_name}:not_callable")
    finally:
        sys.modules.pop(module_name, None)


def test_factory_returning_non_harness_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    module_name, _ = _write_temp_module(tmp_path)
    try:
        deps = _fake_deps(tmp_path)
        with pytest.raises(RegistryError) as excinfo:
            load_harness(f"{module_name}:returns_object", "p", {}, deps)
        message = str(excinfo.value)
        assert "did not return a Harness" in message
        assert "run" in message
        assert "capabilities" in message
        assert "name" in message

        with pytest.raises(RegistryError) as excinfo:
            load_harness(f"{module_name}:returns_only_run", "p", {}, deps)
        assert "capabilities" in str(excinfo.value)

        with pytest.raises(RegistryError, match="class"):
            load_harness(f"{module_name}:returns_class", "p", {}, deps)

        with pytest.raises(RegistryError) as excinfo:
            load_harness(f"{module_name}:raises_error", "p", {}, deps)
        assert "factory exploded" in str(excinfo.value)
        assert "RuntimeError" in str(excinfo.value)
        assert isinstance(excinfo.value.__cause__, RuntimeError)
    finally:
        sys.modules.pop(module_name, None)


def test_native_factory_spec_loads_as_callable() -> None:
    factory = load_factory("factory_graph.harness.native:create")
    assert callable(factory)


def test_unused_registry_aliases_are_removed() -> None:
    import factory_graph.harness.registry as registry

    assert not hasattr(registry, "load")
    assert not hasattr(registry, "create_harness")
    assert not hasattr(registry, "build_harness")
