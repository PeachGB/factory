from __future__ import annotations

import os
import shlex
import stat
from pathlib import Path

import pytest

from factory_graph import unit


@pytest.fixture(autouse=True)
def _ignore_host_packaged_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must not depend on whether this machine installed the package."""
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", tmp_path / "no-packaged.service")


def _fake_systemctl(
    tmp_path: Path, *, fragment: str = "", show_rc: int = 0,
    enabled: str = "enabled", enabled_rc: int = 0,
) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "systemctl.log"
    script = bindir / "systemctl"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(log))}\n'
        'case "$2" in\n'
        f'  show) printf "%s\\n" {shlex.quote(fragment)}; exit {show_rc};;\n'
        '  is-active) echo active; exit 0;;\n'
        f'  is-enabled) printf "%s\\n" {shlex.quote(enabled)}; exit {enabled_rc};;\n'
        'esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bindir, log


def _fake_env(tmp_path: Path, bindir: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
    }


def test_unit_text_matches_contract_and_quotes_executable() -> None:
    text = unit.unit_text("/opt/my tools%/factory-graph")
    assert "[Unit]" in text and "Description=factory-graph service" in text
    unit_section = text.split("[Service]")[0]
    assert "StartLimitIntervalSec=300" in unit_section
    assert "StartLimitBurst=5" in unit_section
    assert "Type=exec" in text
    assert 'ExecStart="/opt/my tools%%/factory-graph" serve' in text
    assert "Restart=on-failure" in text and "RestartSec=5" in text
    assert "KillMode=mixed" in text and "TimeoutStopSec=30" in text
    assert "UMask=0077" in text and "NoNewPrivileges=yes" in text
    assert "WantedBy=default.target" in text
    assert "EnvironmentFile" not in text


def test_packaged_unit_matches_generated_unit() -> None:
    packaged = Path(__file__).resolve().parents[1] / "packaging/arch/factory-graph.service"
    assert packaged.read_text(encoding="utf-8") == unit.unit_text("/usr/bin/factory-graph")


def test_install_uninstall_status_with_fake_systemctl(tmp_path: Path) -> None:
    bindir, log = _fake_systemctl(tmp_path)
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
    }
    path = unit.unit_path(env)
    assert path == tmp_path / "config" / "systemd" / "user" / "factory-graph.service"
    assert unit.status(env) == {
        "installed": False, "active": True, "enabled": True, "path": str(path),
    }

    unit.install(env)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert path.read_text(encoding="utf-8") == unit.unit_text(unit.find_executable(env))
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user daemon-reload" in calls
    assert "--user enable --now factory-graph.service" in calls
    assert unit.status(env)["installed"] is True
    assert not list(path.parent.glob(f".{path.name}-*"))

    unit.uninstall(env)
    assert not path.exists()
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user disable --now factory-graph.service" in calls


def test_missing_systemctl_is_a_clear_message(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "home"), "PATH": str(tmp_path / "empty")}
    with pytest.raises(unit.UnitError, match="systemctl"):
        unit.install(env)
    status = unit.status(env)
    assert status["installed"] is False
    assert status["active"] is False and status["enabled"] is False


def test_unit_path_defaults_to_home_config(tmp_path: Path) -> None:
    path = unit.unit_path({"HOME": str(tmp_path)})
    assert path == tmp_path / ".config" / "systemd" / "user" / "factory-graph.service"


def test_status_uses_fragment_path_from_systemd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, log = _fake_systemctl(tmp_path, fragment=str(packaged))
    env = _fake_env(tmp_path, bindir)

    result = unit.status(env)
    assert result["installed"] is True
    assert result["path"] == str(packaged)
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user show --property=FragmentPath --value factory-graph.service" in calls


def test_status_finds_packaged_unit_without_systemd_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, _ = _fake_systemctl(tmp_path, show_rc=1)
    env = _fake_env(tmp_path, bindir)

    result = unit.status(env)
    assert result["installed"] is True
    assert result["path"] == str(packaged)


def test_install_refuses_when_packaged_unit_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, log = _fake_systemctl(tmp_path)
    env = _fake_env(tmp_path, bindir)

    with pytest.raises(unit.UnitError, match="package"):
        unit.install(env)
    assert not unit.unit_path(env).exists()
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "enable" not in calls and "start" not in calls and "daemon-reload" not in calls


def test_uninstall_refuses_packaged_unit_and_reports_nothing_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, log = _fake_systemctl(tmp_path, fragment=str(packaged))
    env = _fake_env(tmp_path, bindir)

    with pytest.raises(unit.UnitError, match="package"):
        unit.uninstall(env)
    assert packaged.is_file()
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "disable" not in calls and "stop" not in calls

    packaged.unlink()
    if log.exists():
        log.write_text("", encoding="utf-8")
    with pytest.raises(unit.UnitError, match="no factory-graph user unit"):
        unit.uninstall(env)
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "disable" not in calls and "stop" not in calls


def test_cli_service_status_and_uninstall_use_packaged_or_empty_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from factory_graph import cli

    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, log = _fake_systemctl(tmp_path, fragment=str(packaged))
    env = _fake_env(tmp_path, bindir)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    assert cli.main(["service", "status"]) == 0
    status_out = capsys.readouterr().out
    assert "installed: True" in status_out
    assert f"path: {packaged}" in status_out

    assert cli.main(["service", "uninstall"]) == 1
    captured = capsys.readouterr()
    assert "service uninstalled" not in captured.out
    assert "package" in captured.err
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "disable" not in calls and "stop" not in calls

    packaged.unlink()
    if log.exists():
        log.write_text("", encoding="utf-8")
    assert cli.main(["service", "uninstall"]) == 1
    captured = capsys.readouterr()
    assert "service uninstalled" not in captured.out
    assert "no factory-graph user unit" in captured.err
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "disable" not in calls and "stop" not in calls


@pytest.mark.parametrize(
    ("enabled", "rc"),
    [("disabled", 1), ("masked", 1), ("linked", 0), ("", 0)],
)
def test_status_requires_enabled_not_just_success(
    tmp_path: Path, enabled: str, rc: int,
) -> None:
    bindir, _ = _fake_systemctl(tmp_path, enabled=enabled, enabled_rc=rc)
    env = _fake_env(tmp_path, bindir)
    user = unit.unit_path(env)
    user.parent.mkdir(parents=True)
    user.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")

    result = unit.status(env)
    assert result["installed"] is True
    assert result["enabled"] is False


def test_status_without_systemd_does_not_report_enabled(tmp_path: Path) -> None:
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PATH": str(tmp_path / "empty"),
    }
    user = unit.unit_path(env)
    user.parent.mkdir(parents=True)
    user.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")

    result = unit.status(env)
    assert result["installed"] is True
    assert result["enabled"] is False


def test_uninstall_removes_user_unit_when_manager_still_reports_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, log = _fake_systemctl(tmp_path, fragment=str(packaged))
    env = _fake_env(tmp_path, bindir)
    user = unit.unit_path(env)
    user.parent.mkdir(parents=True)
    user.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")

    assert unit.uninstall(env) is None
    assert not user.exists()
    assert packaged.is_file()
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user disable --now factory-graph.service" in calls
    assert "--user daemon-reload" in calls


def test_uninstall_succeeds_when_disable_removes_linked_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "systemctl.log"
    env = _fake_env(tmp_path, bindir)
    user = unit.unit_path(env)
    user.parent.mkdir(parents=True)
    user.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    script = bindir / "systemctl"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(log))}\n'
        'case "$2" in\n'
        '  show) exit 0;;\n'
        f'  disable) rm -f {shlex.quote(str(user))}; exit 0;;\n'
        'esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    assert unit.uninstall(env) is None
    assert not user.exists()
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user disable --now factory-graph.service" in calls
    assert "--user daemon-reload" in calls


def test_cli_uninstall_points_at_packaged_unit_when_user_unit_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from factory_graph import cli

    packaged = tmp_path / "usr/lib/systemd/user/factory-graph.service"
    packaged.parent.mkdir(parents=True)
    packaged.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")
    monkeypatch.setattr(unit, "PACKAGED_UNIT_PATH", packaged)
    bindir, _ = _fake_systemctl(tmp_path)
    env = _fake_env(tmp_path, bindir)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    user = unit.unit_path(env)
    user.parent.mkdir(parents=True)
    user.write_text(unit.unit_text("/usr/bin/factory-graph"), encoding="utf-8")

    assert cli.main(["service", "uninstall"]) == 0
    out = capsys.readouterr().out
    assert "service uninstalled" in out
    assert "systemctl --user enable factory-graph.service" in out
    assert not user.exists()
