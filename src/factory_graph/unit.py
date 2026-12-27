"""The systemd user unit for the factory-graph service (ARCHITECTURE 1.1)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from . import proc

UNIT_NAME = "factory-graph.service"
_TIMEOUT_S = 30.0


class UnitError(RuntimeError):
    """A unit operation failed with a message suitable for the user."""


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    source = os.environ if env is None else env
    allowed = (
        "PATH", "HOME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
        "DBUS_SESSION_BUS_ADDRESS",
    )
    return {key: source[key] for key in allowed if key in source}


def unit_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    config_home = source.get("XDG_CONFIG_HOME")
    if config_home:
        base = Path(config_home)
    else:
        home = source.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".config"
    return base / "systemd" / "user" / UNIT_NAME


def find_executable(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and Path(argv0).name == "factory-graph":
        candidate = Path(argv0).expanduser().resolve()
        if candidate.exists():
            return candidate
    found = shutil.which("factory-graph", path=source.get("PATH"))
    if found:
        return Path(found).resolve()
    sibling = Path(sys.executable).with_name("factory-graph")
    if sibling.exists():
        return sibling.resolve()
    raise UnitError(
        "cannot find the factory-graph executable; install it or check PATH",
    )


def _systemd_arg(value: str) -> str:
    text = str(value).replace("%", "%%")
    if any(char.isspace() or char in '\\"\'$' for char in text):
        text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def unit_text(executable: str | Path | None = None) -> str:
    exe = find_executable() if executable is None else Path(executable)
    return (
        "[Unit]\n"
        "Description=factory-graph service\n"
        "[Service]\n"
        "Type=exec\n"
        f"ExecStart={_systemd_arg(str(exe))} serve\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "KillMode=mixed\n"
        "TimeoutStopSec=30\n"
        "UMask=0077\n"
        "NoNewPrivileges=yes\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(tmp_name, path)
        tmp_name = ""
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _systemctl(env: Mapping[str, str], *args: str) -> proc.ProcResult:
    binary = shutil.which("systemctl", path=env.get("PATH"))
    if binary is None:
        raise UnitError(
            "systemctl is not available; install systemd or run "
            "'factory-graph serve' manually",
        )
    try:
        return proc.run(
            [binary, "--user", *args],
            env=env,
            timeout_s=_TIMEOUT_S,
            merge_stderr=True,
        )
    except OSError as exc:
        raise UnitError(f"cannot run systemctl: {exc}") from exc


def _check(result: proc.ProcResult, action: str) -> None:
    if result.exit_code == 0 and not result.timed_out:
        return
    output = result.stdout.decode("utf-8", "replace").strip()
    if result.timed_out:
        detail = "timed out"
    else:
        detail = output or f"exit code {result.exit_code}"
    raise UnitError(f"systemctl {action} failed: {detail}")


def install(env: Mapping[str, str] | None = None) -> None:
    child_env = _env(env)
    path = unit_path(env)
    # Fail before writing if systemd is not present.
    if shutil.which("systemctl", path=child_env.get("PATH")) is None:
        raise UnitError(
            "systemctl is not available; install systemd or run "
            "'factory-graph serve' manually",
        )
    text = unit_text(find_executable(env))
    _atomic_write(path, text)
    _check(_systemctl(child_env, "daemon-reload"), "daemon-reload")
    _check(
        _systemctl(child_env, "enable", "--now", UNIT_NAME),
        "enable --now",
    )


def uninstall(env: Mapping[str, str] | None = None) -> None:
    child_env = _env(env)
    path = unit_path(env)
    if shutil.which("systemctl", path=child_env.get("PATH")) is None:
        raise UnitError(
            "systemctl is not available; remove the unit file manually: "
            f"{path}",
        )
    if path.exists():
        result = _systemctl(child_env, "disable", "--now", UNIT_NAME)
        if result.exit_code not in (0, 1):
            _check(result, "disable --now")
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        _check(_systemctl(child_env, "daemon-reload"), "daemon-reload")
    return None


def status(env: Mapping[str, str] | None = None) -> dict[str, object]:
    child_env = _env(env)
    path = unit_path(env)
    installed = path.is_file()
    active = False
    enabled = False
    if shutil.which("systemctl", path=child_env.get("PATH")) is not None:
        try:
            active_result = _systemctl(child_env, "is-active", UNIT_NAME)
            active = active_result.exit_code == 0 and not active_result.timed_out
            enabled_result = _systemctl(child_env, "is-enabled", UNIT_NAME)
            enabled = enabled_result.exit_code == 0 and not enabled_result.timed_out
        except UnitError:
            active = False
            enabled = False
    return {
        "installed": installed,
        "active": active,
        "enabled": enabled,
        "path": str(path),
    }
