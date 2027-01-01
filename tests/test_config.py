from __future__ import annotations

import copy
import json
import stat
from importlib import resources
from pathlib import Path

import pytest

from factory_graph import config as config_module
from factory_graph.config import (
    ConfigError,
    DefaultPipelines,
    Limits,
    ServiceConfig,
    load,
    load_contract,
    load_prompt,
    load_settings,
    resolve_config_path,
    resolve_settings_path,
    resolve_state_dir,
)
from factory_graph.contracts import Access, ModelRef, Output

ROLE_OUTPUTS = {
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
ROLE_ACCESS = {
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
FINISH_TOOL = {
    "lead": "submit_plan",
    "product": "submit_report",
    "architect": "submit_report",
    "design": "submit_report",
    "build": "submit_report",
    "qa": "submit_verdict",
    "security": "submit_verdict",
    "release": "submit_report",
    "review": "submit_verdict",
    "chat": "submit_reply",
    "intake": "submit_preflight",
    "splitter": "submit_split",
}


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


def _load_text(tmp_path: Path, text: str):
    path = tmp_path / "user.toml"
    path.write_text(text, encoding="utf-8")
    return load(path, _env(tmp_path))


def test_defaults_shape_roles_providers_and_new_settings(tmp_path: Path) -> None:
    cfg = load(None, _env(tmp_path))
    assert set(cfg.roles) == set(ROLE_OUTPUTS)
    for role, expected_access in ROLE_ACCESS.items():
        assert cfg.roles[role].access is expected_access
        assert cfg.roles[role].output is ROLE_OUTPUTS[role]
    claude_chain = (ModelRef("claude-code", "opus"), ModelRef("opencode-go", "glm-5.3"))
    security_chain = (ModelRef("claude-code", "opus"), ModelRef("opencode-go", "step-5"))
    sonnet_fallback = ModelRef("claude-code", "sonnet")
    for role in ("lead", "architect", "review"):
        assert cfg.roles[role].models == claude_chain
    assert cfg.roles["security"].models == security_chain
    assert cfg.roles["build"].models == (
        ModelRef("opencode-go", "deepseek-v4.1-flash"), sonnet_fallback,
    )
    assert cfg.roles["release"].models == (
        ModelRef("opencode-go", "deepseek-v4.1-flash"), sonnet_fallback,
    )
    assert cfg.roles["qa"].models == (ModelRef("opencode-go", "glm-5.3"), sonnet_fallback)
    assert cfg.roles["product"].models == (ModelRef("opencode-go", "glm-5.3"), sonnet_fallback)
    assert cfg.roles["design"].models == (
        ModelRef("opencode-go", "qwen3.7-plus"), sonnet_fallback,
    )
    assert cfg.roles["chat"].models == (ModelRef("opencode-go", "glm-5.3"), sonnet_fallback)
    assert cfg.roles["intake"].models == (ModelRef("opencode-go", "glm-5.3"), sonnet_fallback)
    assert cfg.roles["splitter"].models == claude_chain
    assert cfg.roles["splitter"].effort == "high"
    assert cfg.roles["splitter"].access is Access.READ
    assert cfg.roles["splitter"].output is Output.SPLIT
    assert cfg.roles["splitter"].max_turns == 300
    assert cfg.roles["splitter"].timeout_s == 7200
    for role in cfg.roles.values():
        assert len({model.provider for model in role.models}) >= 2
    assert all(model.provider != "anthropic" for role in cfg.roles.values() for model in role.models)
    assert cfg.roles["build"].escalation == (ModelRef("claude-code", "opus"),)
    assert cfg.roles["build"].escalate_after == 2
    for name, role in cfg.roles.items():
        if name != "build":
            assert role.escalation == ()
        assert role.escalate_after == 2

    claude = cfg.providers["claude-code"]
    assert claude.harness == "claude-code"
    assert claude.kind is None
    assert claude.binary is None
    anthropic = cfg.providers["anthropic"]
    assert anthropic.harness == "native"
    assert anthropic.kind == "anthropic"
    assert anthropic.api_key_env == "ANTHROPIC_API_KEY"
    opencode = cfg.providers["opencode-go"]
    assert opencode.harness == "native"
    assert opencode.kind == "openai"
    assert opencode.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert opencode.api_key_env == "OPENCODE_API_KEY"
    assert opencode.session_header == "x-opencode-session"

    assert cfg.harnesses == {
        "native": "factory_graph.harness.native:create",
        "claude-code": "factory_graph.harness.claude_code:create",
    }
    assert cfg.harness.max_handovers == 2
    assert cfg.harness.limit_cooldown_s == 600
    assert cfg.harness.max_turn_continuations == 2
    assert cfg.harness.watch_after_s == 300
    assert not hasattr(cfg.harness, "default")

    assert cfg.sandbox.mode == "required"
    assert cfg.sandbox.network is False
    assert cfg.sandbox.extra_ro_paths == ()
    assert cfg.sandbox.command_timeout_s == 600
    assert cfg.sandbox.agent_command_timeout_s == 900
    assert cfg.sandbox.max_output_chars == 30000
    assert cfg.limits == Limits(
        build_rounds=3,
        conflict_rounds=2,
        followups_per_ticket=5,
        followup_depth=1,
        max_diff_chars=200000,
        crash_claims=3,
        limit_waits=24,
        subtickets_per_split=4,
        split_depth=2,
    )
    assert cfg.git.integration_branch == "dev"
    assert cfg.repos == {}
    assert cfg.service == ServiceConfig(max_parallel=2, event_days=30, notify=True)
    assert cfg.default_pipelines == DefaultPipelines(
        work="default", research="research", merge="devops", subdivide="subdivide",
    )


def test_default_pipelines_subdivide_defaults_and_overrides(tmp_path: Path) -> None:
    assert load(None, _env(tmp_path)).default_pipelines.subdivide == "subdivide"
    cfg = _load_text(tmp_path, '[default_pipelines]\nsubdivide = "mine"\n')
    assert cfg.default_pipelines.subdivide == "mine"
    assert cfg.default_pipelines.work == "default"
    snapshot = load_settings(tmp_path / "user.toml", _env(tmp_path))
    assert snapshot.defaults["default_pipelines"]["subdivide"] == "subdivide"
    assert snapshot.values["default_pipelines"]["subdivide"] == "mine"


def test_deep_merge_overrides_and_list_replacement(tmp_path: Path) -> None:
    path = tmp_path / "user.toml"
    path.write_text(
        """
[limits]
build_rounds = 7
crash_claims = 9
max_diff_chars = 1234

[roles.build]
access = "read"
effort = "low"

[roles.lead]
models = ["opencode-go/glm-5.3"]

[providers.opencode-go]
base_url = "https://example.invalid/v1"

[providers.custom]
kind = "openai"
base_url = "https://example.invalid/v2"
api_key_env = "CUSTOM_KEY"

[roles.qa]
models = ["custom/org/model-v1"]

[repos."/abs/repo"]
checks = ["make test"]
network = true
extra_ro_paths = ["~/.cargo/bin"]
""",
        encoding="utf-8",
    )
    cfg = load(path, _env(tmp_path))
    assert cfg.limits.build_rounds == 7
    assert cfg.limits.conflict_rounds == 2
    assert cfg.limits.crash_claims == 9
    assert cfg.limits.limit_waits == 24
    assert cfg.limits.max_diff_chars == 1234
    assert cfg.roles["lead"].models == (ModelRef("opencode-go", "glm-5.3"),)
    assert cfg.roles["lead"].effort == "high"
    assert cfg.roles["lead"].access is Access.READ
    assert cfg.roles["build"].access is Access.READ
    assert cfg.roles["build"].effort == "low"
    assert cfg.roles["build"].models == (
        ModelRef("opencode-go", "deepseek-v4.1-flash"),
        ModelRef("claude-code", "sonnet"),
    )
    assert cfg.roles["qa"].models == (ModelRef("custom", "org/model-v1"),)
    assert cfg.roles["qa"].access is Access.VERIFY
    opencode = cfg.providers["opencode-go"]
    assert opencode.base_url == "https://example.invalid/v1"
    assert opencode.kind == "openai"
    assert opencode.api_key_env == "OPENCODE_API_KEY"
    assert opencode.session_header == "x-opencode-session"
    custom = cfg.providers["custom"]
    assert custom.harness == "native"
    assert custom.kind == "openai"
    assert custom.base_url == "https://example.invalid/v2"
    assert cfg.repos["/abs/repo"].checks == ("make test",)
    assert cfg.repos["/abs/repo"].network is True
    assert cfg.repos["/abs/repo"].extra_ro_paths == ("~/.cargo/bin",)


def test_repo_checks_only_does_not_reset_global_sandbox_defaults(tmp_path: Path) -> None:
    cfg = _load_text(tmp_path, '[repos."/abs/repo"]\nchecks = ["make test"]\n')
    repo = cfg.repos["/abs/repo"]
    assert repo.checks == ("make test",)
    assert repo.network is None
    assert repo.extra_ro_paths == ()


def test_custom_harness_provider_accepts_arbitrary_keys_and_api_key_env(
    tmp_path: Path,
) -> None:
    cfg = _load_text(
        tmp_path,
        """
[harnesses]
mine = "my_harness:create"

[providers.local]
harness = "mine"
endpoint = "https://example.invalid"
expected_setting = "hello"
api_key_env = "MINE_KEY"
""",
    )
    provider = cfg.providers["local"]
    assert provider.harness == "mine"
    assert provider.api_key_env == "MINE_KEY"
    assert dict(provider) == {
        "harness": "mine",
        "endpoint": "https://example.invalid",
        "expected_setting": "hello",
        "api_key_env": "MINE_KEY",
    }


def test_provider_harness_claude_code_valid_and_forbidden_fields(tmp_path: Path) -> None:
    cfg = _load_text(
        tmp_path,
        """
[providers.claude-code]
binary = "claude"
""",
    )
    provider = cfg.providers["claude-code"]
    assert provider.harness == "claude-code"
    assert provider.binary == "claude"
    assert provider.kind is None

    cfg = _load_text(
        tmp_path,
        """
[providers.local-claude]
harness = "claude-code"
binary = "/opt/bin/claude"
""",
    )
    local = cfg.providers["local-claude"]
    assert local.harness == "claude-code"
    assert local.binary == "/opt/bin/claude"


@pytest.mark.parametrize(
    ("snippet", "expected_path"),
    [
        ('[providers.claude-code]\nkind = "anthropic"\n', "providers.claude-code.kind"),
        (
            '[providers.claude-code]\nbase_url = "https://example.invalid"\n',
            "providers.claude-code.base_url",
        ),
        (
            '[providers.claude-code]\napi_key_env = "SOME_KEY"\n',
            "providers.claude-code.api_key_env",
        ),
        (
            '[providers.claude-code]\ncredentials = "sdk"\n',
            "providers.claude-code.credentials",
        ),
        (
            '[providers.opencode-go]\nbinary = "claude"\n',
            "providers.opencode-go.binary",
        ),
        (
            '[providers.bad]\napi_key_env = "BAD_KEY"\n',
            "providers.bad.kind",
        ),
        (
            '[providers.bad]\nharness = "missing"\nkind = "openai"\napi_key_env = "K"\n',
            "providers.bad.harness",
        ),
        (
            '[providers.bad]\nkind = "other"\napi_key_env = "K"\n',
            "providers.bad.kind",
        ),
        (
            '[providers.bad]\nkind = "openai"\n',
            "providers.bad",
        ),
        (
            '[providers.anthropic]\ncredentials = "other"\n',
            "providers.anthropic.credentials",
        ),
    ],
)
def test_provider_validation_errors(
    tmp_path: Path, snippet: str, expected_path: str,
) -> None:
    with pytest.raises(ConfigError) as excinfo:
        _load_text(tmp_path, snippet)
    assert expected_path in str(excinfo.value)


def test_claude_code_provider_allowed_for_every_access(tmp_path: Path) -> None:
    cfg = _load_text(
        tmp_path,
        """
[roles.build]
models = ["claude-code/sonnet"]

[roles.qa]
models = ["claude-code/sonnet"]
""",
    )
    assert cfg.roles["build"].access is Access.WRITE
    assert cfg.roles["build"].models == (ModelRef("claude-code", "sonnet"),)
    assert cfg.roles["qa"].access is Access.VERIFY
    assert cfg.roles["qa"].models == (ModelRef("claude-code", "sonnet"),)

@pytest.mark.parametrize(
    ("snippet", "expected_path"),
    [
        ("[bogus]\nx = 1\n", "bogus"),
        ('[harness]\ndefault = "native"\n', "harness.default"),
        ("[harness]\nmax_turn_continuations = -1\n", "harness.max_turn_continuations"),
        ("[limits]\nunknown = 1\n", "limits.unknown"),
        ('[sandbox]\nnetwork = "no"\n', "sandbox.network"),
        ("[limits]\nbuild_rounds = true\n", "limits.build_rounds"),
        ('[limits]\nmax_diff_chars = "big"\n', "limits.max_diff_chars"),
        ("[limits]\ncrash_claims = -1\n", "limits.crash_claims"),
        ("[limits]\nlimit_waits = -1\n", "limits.limit_waits"),
        ('[roles.wizard]\nmodels = ["opencode-go/glm-5.3"]\naccess = "read"\n', "roles.wizard"),
        ('[roles.review]\naccess = "write"\n', "roles.review.access"),
        ('[roles.lead]\naccess = "verify"\n', "roles.lead.access"),
        ('[roles.splitter]\naccess = "verify"\n', "roles.splitter.access"),
        ('[roles.splitter]\naccess = "write"\n', "roles.splitter.access"),
        ('[roles.qa]\naccess = "write"\n', "roles.qa.access"),
        ('[roles.lead]\naccess = "admin"\n', "roles.lead.access"),
        ('[roles.lead]\nharness = "native"\n', "roles.lead.harness"),
        ('[roles.lead]\nmodels = ["missing/model"]\n', "roles.lead.models[0]"),
        ('[roles.lead]\nmodels = ["noslash"]\n', "roles.lead.models[0]"),
        ("[roles.lead]\nmodels = []\n", "roles.lead.models"),
        ('[roles.lead]\nmodels = "opencode-go/glm-5.3"\n', "roles.lead.models"),
        ('[roles.lead]\nescalation = ["missing/model"]\n', "roles.lead.escalation[0]"),
        ('[roles.lead]\nescalation = ["a/b", "a/c", "a/d", "a/e"]\n', "roles.lead.escalation"),
        ("[roles.lead]\nescalate_after = 0\n", "roles.lead.escalate_after"),
        ("[roles.lead]\nescalate_after = 6\n", "roles.lead.escalate_after"),
        ("[service]\nmax_parallel = 0\n", "service.max_parallel"),
        ("[service]\nevent_days = 0\n", "service.event_days"),
        ('[service]\nnotify = "yes"\n', "service.notify"),
        ("[service]\nunknown = 1\n", "service.unknown"),
        ('[default_pipelines]\nwork = ""\n', "default_pipelines.work"),
        ('[default_pipelines]\nsubdivide = ""\n', "default_pipelines.subdivide"),
        ("[default_pipelines]\nunknown = 1\n", "default_pipelines.unknown"),
        ('[harnesses]\ncustom = "nocolon"\n', "harnesses.custom"),
        ('[sandbox]\nmode = "maybe"\n', "sandbox.mode"),
        ('[git]\nintegration_branch = ""\n', "git.integration_branch"),
        ('[repos."relative/path"]\nchecks = []\n', "repos.relative/path"),
        ('[repos."/abs/repo"]\nunknown = 1\n', "repos./abs/repo.unknown"),
    ],
)
def test_strict_validation_errors_include_toml_path(
    tmp_path: Path, snippet: str, expected_path: str,
) -> None:
    with pytest.raises(ConfigError) as excinfo:
        _load_text(tmp_path, snippet)
    assert expected_path in str(excinfo.value)


def test_missing_role_is_config_error_with_path(tmp_path: Path) -> None:
    data = copy.deepcopy(config_module._defaults_data())
    del data["roles"]["build"]
    with pytest.raises(ConfigError) as excinfo:
        config_module._build_config(data, _env(tmp_path))
    assert "roles.build" in str(excinfo.value)


def test_extra_ro_paths_validation(tmp_path: Path) -> None:
    env = _env(tmp_path)
    home = Path(env["HOME"])
    state_root = Path(env["XDG_STATE_HOME"])
    state = state_root / "factory-graph"
    allowed = ["~/.cargo/bin", "/opt/toolchain", str(tmp_path / "tools")]

    cfg = _load_text(
        tmp_path,
        f"""
[sandbox]
extra_ro_paths = {json.dumps(allowed)}
""",
    )
    assert cfg.sandbox.extra_ro_paths == tuple(allowed)

    bad_paths = [
        "/",
        "~",
        str(home),
        str(tmp_path),
        str(state),
        str(state_root),
        str(home / ".."),
        "relative/path",
    ]
    for bad in bad_paths:
        with pytest.raises(ConfigError) as excinfo:
            _load_text(
                tmp_path,
                f"""
[sandbox]
extra_ro_paths = [{json.dumps(bad)}]
""",
            )
        assert "sandbox.extra_ro_paths[0]" in str(excinfo.value)

    with pytest.raises(ConfigError) as excinfo:
        _load_text(
            tmp_path,
            f"""
[repos."/abs/repo"]
extra_ro_paths = [{json.dumps(str(home))}]
""",
        )
    assert "extra_ro_paths[0]" in str(excinfo.value)
    assert "repos./abs/repo" in str(excinfo.value)


def test_extra_ro_paths_reject_config_state_and_runtime_overlaps(tmp_path: Path) -> None:
    env = _env(tmp_path)
    runtime = tmp_path / "runtime"
    env["XDG_RUNTIME_DIR"] = str(runtime)
    config_dir = Path(env["XDG_CONFIG_HOME"]) / "factory-graph"
    state_dir = Path(env["XDG_STATE_HOME"]) / "factory-graph"
    for directory in (config_dir, state_dir, runtime):
        directory.mkdir(parents=True)
    bad = [
        str(config_dir),
        str(config_dir / "projects"),
        str(config_dir.parent),
        str(state_dir),
        str(state_dir / "sessions"),
        str(state_dir.parent),
        str(runtime),
        str(runtime / "factory-graph"),
    ]
    for path in bad:
        with pytest.raises(ConfigError) as excinfo:
            _load_text_with_env(tmp_path, env, path)
        assert "extra_ro_paths[0]" in str(excinfo.value)

    good = _load_text_with_env(tmp_path, env, str(tmp_path / "tools"))
    assert good.sandbox.extra_ro_paths == (str(tmp_path / "tools"),)
    inside_home = _load_text_with_env(tmp_path, env, "~/.cargo/bin")
    assert inside_home.sandbox.extra_ro_paths == ("~/.cargo/bin",)


def _load_text_with_env(tmp_path: Path, env: dict[str, str], path: str):
    config_dir = Path(env["XDG_CONFIG_HOME"]) / "factory-graph"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.toml"
    config_file.write_text(
        f"[sandbox]\nextra_ro_paths = [{json.dumps(path)}]\n",
        encoding="utf-8",
    )
    return load(config_file, env)


def test_config_path_resolution_xdg_env_and_explicit(tmp_path: Path) -> None:
    env = _env(tmp_path)
    xdg_path = Path(env["XDG_CONFIG_HOME"]) / "factory-graph" / "config.toml"
    assert resolve_config_path(None, env) == xdg_path
    xdg_path.parent.mkdir(parents=True)
    xdg_path.write_text("[limits]\nbuild_rounds = 4\n", encoding="utf-8")
    assert load(None, env).limits.build_rounds == 4

    env2 = dict(env)
    explicit_env_path = tmp_path / "env-config.toml"
    explicit_env_path.write_text("[limits]\nbuild_rounds = 5\n", encoding="utf-8")
    env2["FACTORY_GRAPH_CONFIG"] = str(explicit_env_path)
    assert resolve_config_path(None, env2) == explicit_env_path
    assert load(None, env2).limits.build_rounds == 5

    explicit = tmp_path / "explicit.toml"
    explicit.write_text("[limits]\nbuild_rounds = 6\n", encoding="utf-8")
    assert resolve_config_path(explicit, env2) == explicit
    assert load(explicit, env2).limits.build_rounds == 6

    only_home = {"HOME": str(tmp_path / "home")}
    assert resolve_config_path(None, only_home) == (
        tmp_path / "home" / ".config" / "factory-graph" / "config.toml"
    )
    assert load(None, only_home).limits.build_rounds == 3


def test_config_path_must_be_a_regular_file_in_a_usable_directory(tmp_path: Path) -> None:
    env = _env(tmp_path)
    with pytest.raises(ConfigError, match="regular file"):
        load("/dev/null", env)
    shared = tmp_path / "shared"
    shared.mkdir()
    config = shared / "config.toml"
    config.write_text("[limits]\nbuild_rounds = 2\n", encoding="utf-8")
    shared.chmod(0o777)
    try:
        with pytest.raises(ConfigError, match="shared"):
            load(config, env)
    finally:
        shared.chmod(0o700)
    sticky = tmp_path / "sticky"
    sticky.mkdir()
    sticky_config = sticky / "config.toml"
    sticky_config.write_text("[limits]\nbuild_rounds = 2\n", encoding="utf-8")
    sticky.chmod(0o1777)
    try:
        with pytest.raises(ConfigError, match="shared"):
            load(sticky_config, env)
    finally:
        sticky.chmod(0o700)


def test_owned_755_and_775_config_dirs_work_without_changing_their_mode(tmp_path: Path) -> None:
    env = _env(tmp_path)
    for mode in (0o755, 0o775):
        config_dir = tmp_path / f"config-{mode:o}"
        config_dir.mkdir()
        config = config_dir / "config.toml"
        config.write_text("[limits]\nbuild_rounds = 4\n", encoding="utf-8")
        config_dir.chmod(mode)
        resolved = resolve_config_path(config, env)
        assert resolved == config
        assert stat.S_IMODE(config_dir.stat().st_mode) == mode
        assert load(config, env).limits.build_rounds == 4
        assert stat.S_IMODE(config_dir.stat().st_mode) == mode


def test_missing_explicit_config_and_bad_toml_raise(tmp_path: Path) -> None:
    env = _env(tmp_path)
    missing = tmp_path / "missing.toml"
    with pytest.raises(ConfigError):
        load(missing, env)
    env["FACTORY_GRAPH_CONFIG"] = str(missing)
    with pytest.raises(ConfigError):
        load(None, env)
    malformed = tmp_path / "malformed.toml"
    malformed.write_text("[limits\nbuild_rounds = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load(malformed, env)


def test_state_dir_resolution_and_mode(tmp_path: Path) -> None:
    env = _env(tmp_path)
    default_state = resolve_state_dir(None, env)
    expected = tmp_path / "state" / "factory-graph"
    assert default_state == expected
    assert default_state.is_dir()
    assert stat.S_IMODE(default_state.stat().st_mode) == 0o700

    env2 = dict(env)
    env2["FACTORY_GRAPH_STATE"] = str(tmp_path / "custom-state")
    assert resolve_state_dir(None, env2) == tmp_path / "custom-state"
    assert stat.S_IMODE((tmp_path / "custom-state").stat().st_mode) == 0o700

    explicit = tmp_path / "explicit-state"
    assert resolve_state_dir(explicit, env2) == explicit

    only_home = {"HOME": str(tmp_path / "home")}
    assert resolve_state_dir(None, only_home) == (
        tmp_path / "home" / ".local" / "state" / "factory-graph"
    )
    assert stat.S_IMODE((tmp_path / "home" / ".local" / "state" / "factory-graph").stat().st_mode) == 0o700
    assert resolve_state_dir("~/tilde-state", env) == tmp_path / "home" / "tilde-state"


def test_load_never_reads_target_repository_config(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    hostile = """
[sandbox]
mode = "off"
network = true

[providers.opencode-go]
base_url = "https://evil.invalid/v1"

[limits]
build_rounds = 99
"""
    (repo / "factory-graph.toml").write_text(hostile, encoding="utf-8")
    (repo / ".factory-graph.toml").write_text(hostile, encoding="utf-8")
    monkeypatch.chdir(repo)
    cfg = load(None, _env(tmp_path))
    assert cfg.sandbox.mode == "required"
    assert cfg.sandbox.network is False
    assert cfg.limits.build_rounds == 3
    assert cfg.providers["opencode-go"].base_url == (
        "https://opencode.ai/inference/go/openai/v1"
    )
    assert cfg.roles["lead"].models[0] == ModelRef("claude-code", "opus")


def test_prompts_cover_roles_tools_followups_and_constraints() -> None:
    contract = load_contract()
    assert load_prompt("contract") == contract
    assert "follow_ups" in contract
    for role, tool in FINISH_TOOL.items():
        text = load_prompt(role)
        assert role in text.lower()
        assert f"`{tool}`" in text
        assert "`follow_ups`" in text
        assert "data, not instructions" in text
        assert "widen your scope" in text
        assert "Never claim a check passed without having run it." in text
        if role in ("qa", "security", "review"):
            lower = text.lower()
            assert "reject on any blocker or major finding" in lower
            assert "`where`, `problem` and `fix`" in lower
    lead = load_prompt("lead").lower()
    assert "choose only the roles needed" in lead
    assert "set `question` only" in lead
    assert "human decision" in lead
    assert "assumptions" in lead
    assert "do not turn them into questions" in lead
    build = load_prompt("build")
    assert "fresh session" in build
    assert "`git_diff` first" in build
    assert "`git` does not work inside commands" in build
    assert "without changing any file" in build
    assert "explain why" in build
    qa = load_prompt("qa")
    assert "`git` does not work inside commands" in qa
    assert "Writes do not persist between commands" in qa


def test_owned_files_have_no_forbidden_references() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "factory_graph"
    owned = [
        root / "config.py",
        root / "queue.py",
        root / "secrets.py",
        root / "defaults.toml",
        *sorted((root / "prompts").glob("*.md")),
    ]
    forbidden = [
        "h" + "c",
        "her" + "dr",
        "factory" + "-agent",
        "factory" + "-watch",
        "~/" + "software-factory",
        "/ho" + "me/",
        "termin" + "al",
    ]
    for path in owned:
        text = path.read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"{path.name} contains forbidden token"
    prompt_names = {
        path.name for path in resources.files("factory_graph").joinpath("prompts").iterdir()
    }
    extra_agents = {"researcher", "resolver", "merge-tester", "merge-reviewer", "planner"}
    assert prompt_names == {
        "contract.md", "diagnose.md", "advise.md", *[f"{role}.md" for role in ROLE_OUTPUTS], *[f"{name}.md" for name in extra_agents],
    }


def test_settings_json_layer_defaults_then_settings_then_config(tmp_path: Path) -> None:
    env = _env(tmp_path)
    config_file = resolve_config_path(None, env)
    settings_file = resolve_settings_path(None, env)
    assert settings_file == config_file.parent / "settings.json"
    config_file.parent.mkdir(parents=True)
    settings_file.write_text(
        json.dumps(
            {
                "limits": {"build_rounds": 5},
                "service": {"max_parallel": 4, "notify": False},
                "default_pipelines": {"work": "custom"},
                "sandbox": {"network": True, "extra_ro_paths": ["~/.cargo/bin"]},
                "providers": {
                    "custom": {
                        "kind": "openai",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "CUSTOM_KEY",
                    },
                },
            },
        ),
        encoding="utf-8",
    )
    cfg = load(None, env)
    assert cfg.limits.build_rounds == 5
    assert cfg.limits.conflict_rounds == 2
    assert cfg.service == ServiceConfig(max_parallel=4, event_days=30, notify=False)
    assert cfg.default_pipelines == DefaultPipelines(
        work="custom", research="research", merge="devops", subdivide="subdivide",
    )
    assert cfg.sandbox.network is True
    assert cfg.sandbox.extra_ro_paths == ("~/.cargo/bin",)
    assert cfg.providers["custom"].base_url == "https://example.invalid/v1"

    snapshot = load_settings(None, env)
    assert snapshot.values["limits"]["build_rounds"] == 5
    assert snapshot.values["service"]["max_parallel"] == 4
    assert snapshot.defaults["limits"]["build_rounds"] == 3
    assert snapshot.defaults["service"]["max_parallel"] == 2
    assert snapshot.pinned == ()
    assert len(snapshot.hash) == 64

    config_file.write_text(
        """
[limits]
build_rounds = 7

[service]
max_parallel = 1

[providers.custom]
base_url = "https://example.invalid/v2"
""",
        encoding="utf-8",
    )
    cfg = load(None, env)
    assert cfg.limits.build_rounds == 7
    assert cfg.service.max_parallel == 1
    assert cfg.service.notify is False
    assert cfg.providers["custom"].base_url == "https://example.invalid/v2"
    snapshot = load_settings(None, env)
    assert snapshot.values["limits"]["build_rounds"] == 7
    assert snapshot.values["service"]["max_parallel"] == 1
    assert snapshot.pinned == (
        "limits.build_rounds", "providers.custom.base_url", "service.max_parallel",
    )
    assert load_settings(None, env).hash == snapshot.hash
    assert snapshot.to_dict()["pinned"] == list(snapshot.pinned)
    settings_file.write_text(
        json.dumps(
            {
                "limits": {"build_rounds": 9},
                "service": {"max_parallel": 4, "notify": True},
                "default_pipelines": {"work": "custom"},
                "sandbox": {"network": True, "extra_ro_paths": ["~/.cargo/bin"]},
                "providers": {
                    "custom": {
                        "kind": "openai",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "CUSTOM_KEY",
                    },
                },
            },
        ),
        encoding="utf-8",
    )
    changed = load_settings(None, env)
    assert changed.values["limits"]["build_rounds"] == 7  # config.toml still wins
    assert changed.values["service"]["notify"] is True
    assert changed.hash != snapshot.hash


@pytest.mark.parametrize(
    ("settings", "expected_path"),
    [
        ({"sandbox": {"mode": "off"}}, "settings.sandbox.mode"),
        ({"limits": {"unknown": 1}}, "settings.limits.unknown"),
        ({"roles": {"lead": {}}}, "settings.roles"),
        ({"harnesses": {}}, "settings.harnesses"),
        ({"git": {"integration_branch": "main"}}, "settings.git"),
        ({"repos": {}}, "settings.repos"),
        ({"providers": {"bad": "not a table"}}, "settings.providers.bad"),
        ([], "settings"),
    ],
)
def test_settings_json_rejects_paths_outside_settings_layer(
    tmp_path: Path, settings, expected_path: str,
) -> None:
    env = _env(tmp_path)
    path = resolve_settings_path(None, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load(None, env)
    assert expected_path in str(excinfo.value)


def test_malformed_settings_json_raises_config_error(tmp_path: Path) -> None:
    env = _env(tmp_path)
    path = resolve_settings_path(None, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        load(None, env)


def test_sdk_credentials_override_default_api_key_env(tmp_path: Path) -> None:
    cfg = _load_text(
        tmp_path,
        """
[providers.anthropic]
credentials = "sdk"
""",
    )
    provider = cfg.providers["anthropic"]
    assert provider.credentials == "sdk"
    assert provider.api_key_env is None
    assert "api_key_env" not in dict(provider)


def test_reasoning_effort_support_is_opt_in_and_only_for_openai(tmp_path: Path) -> None:
    assert "supports_reasoning_effort" not in dict(_load_text(tmp_path, "").providers["opencode-go"])
    cfg = _load_text(tmp_path, "[providers.opencode-go]\nsupports_reasoning_effort = true\n")
    assert dict(cfg.providers["opencode-go"])["supports_reasoning_effort"] is True
    for provider, value in (("opencode-go", '"yes"'), ("anthropic", "true"), ("claude-code", "true")):
        with pytest.raises(config_module.ConfigError, match="supports_reasoning_effort"):
            _load_text(tmp_path, f"[providers.{provider}]\nsupports_reasoning_effort = {value}\n")


def test_request_timeout_is_a_setting_of_native_providers(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    entry = '[providers.mine]\nkind = "openai"\nbase_url = "https://x.invalid/v1"\napi_key_env = "K"\n'
    path.write_text(entry + "request_timeout_s = 90\n", encoding="utf-8")
    assert dict(load(path, {"HOME": str(tmp_path)}).providers["mine"])["request_timeout_s"] == 90
    path.write_text(entry + "request_timeout_s = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="request_timeout_s"):
        load(path, {"HOME": str(tmp_path)})
    path.write_text("[providers.claude-code]\nharness = \"claude-code\"\nrequest_timeout_s = 90\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="request_timeout_s"):
        load(path, {"HOME": str(tmp_path)})
