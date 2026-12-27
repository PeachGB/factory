from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from factory_graph import unit


def _fake_systemctl(tmp_path: Path) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "systemctl.log"
    script = bindir / "systemctl"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {log}\n'
        'case "$2" in\n'
        '  is-active) echo active; exit 0;;\n'
        '  is-enabled) echo enabled; exit 0;;\n'
        'esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bindir, log


def test_unit_text_matches_contract_and_quotes_executable() -> None:
    text = unit.unit_text("/opt/my tools%/factory-graph")
    assert "[Unit]" in text and "Description=factory-graph service" in text
    assert "Type=exec" in text
    assert 'ExecStart="/opt/my tools%%/factory-graph" serve' in text
    assert "Restart=on-failure" in text and "RestartSec=5" in text
    assert "KillMode=mixed" in text and "TimeoutStopSec=30" in text
    assert "UMask=0077" in text and "NoNewPrivileges=yes" in text
    assert "WantedBy=default.target" in text
    assert "EnvironmentFile" not in text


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
