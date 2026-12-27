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
PACKAGED_UNIT_PATH = Path("/usr/lib/systemd/user/factory-graph.service")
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
        "StartLimitIntervalSec=300\n"
        "StartLimitBurst=5\n"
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


def _systemctl(
    env: Mapping[str, str], *args: str, merge_stderr: bool = True,
) -> proc.ProcResult:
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
            merge_stderr=merge_stderr,
        )
    except OSError as exc:
        raise UnitError(f"cannot run systemctl: {exc}") from exc


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _fragment_path(env: Mapping[str, str]) -> Path | None:
    """Ask systemd which unit file it loaded, if a user manager answers."""
    child_env = _env(env)
    if shutil.which("systemctl", path=child_env.get("PATH")) is None:
        return None
    try:
        result = _systemctl(
            child_env, "show", "--property=FragmentPath", "--value", UNIT_NAME,
            merge_stderr=False,
        )
    except UnitError:
        return None
    if result.exit_code != 0 or result.timed_out:
        return None
    lines = [
        line.strip()
        for line in result.stdout.decode("utf-8", "replace").splitlines()
        if line.strip()
    ]
    if not lines:
        return None
    path = Path(lines[-1])
    return path if path.is_absolute() else None


def _installed_unit(env: Mapping[str, str] | None = None) -> Path | None:
    """The unit file systemd would use, or the plain-file fallback when it does not answer."""
    fragment = _fragment_path(env if env is not None else os.environ)
    if fragment is not None and fragment.is_file():
        return fragment
    for candidate in (unit_path(env), PACKAGED_UNIT_PATH):
        if candidate.is_file():
            return candidate
    return None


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
    if PACKAGED_UNIT_PATH.is_file():
        raise UnitError(
            "the service unit is provided by the installed package at "
            f"{PACKAGED_UNIT_PATH}; remove the package instead of installing a user unit"
        )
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
    path = _installed_unit(env)
    if path is not None and _same_path(path, PACKAGED_UNIT_PATH):
        # The manager may still report the packaged unit after a user unit was
        # written without daemon-reload; the user file shadows it once reloaded.
        user_file = unit_path(env)
        if user_file.is_file() and not _same_path(user_file, PACKAGED_UNIT_PATH):
            path = user_file
    if path is None:
        raise UnitError("no factory-graph user unit is installed")
    if _same_path(path, PACKAGED_UNIT_PATH):
        raise UnitError(
            "the service unit is provided by the installed package at "
            f"{PACKAGED_UNIT_PATH}; remove the package instead of uninstalling the unit"
        )
    if shutil.which("systemctl", path=child_env.get("PATH")) is None:
        raise UnitError(
            "systemctl is not available; remove the unit file manually: "
            f"{path}",
        )
    result = _systemctl(child_env, "disable", "--now", UNIT_NAME)
    if result.exit_code not in (0, 1):
        _check(result, "disable --now")
    if path.exists() or path.is_symlink():
        try:
            path.unlink()
        except FileNotFoundError:
            # disable --now can remove a linked unit itself; it was still removed.
            pass
        except OSError as exc:
            raise UnitError(f"cannot remove unit file {path}: {exc}") from exc
    _check(_systemctl(child_env, "daemon-reload"), "daemon-reload")
    return None


def status(env: Mapping[str, str] | None = None) -> dict[str, object]:
    child_env = _env(env)
    found = _installed_unit(env)
    path = found if found is not None else unit_path(env)
    installed = found is not None
    active = False
    enabled = False
    if shutil.which("systemctl", path=child_env.get("PATH")) is not None:
        try:
            active_result = _systemctl(child_env, "is-active", UNIT_NAME)
            active = active_result.exit_code == 0 and not active_result.timed_out
            enabled_result = _systemctl(child_env, "is-enabled", UNIT_NAME)
            lines = [
                line.strip().lower()
                for line in enabled_result.stdout.decode("utf-8", "replace").splitlines()
                if line.strip()
            ]
            state = lines[0] if lines else ""
            enabled = (
                enabled_result.exit_code == 0
                and not enabled_result.timed_out
                and state in ("enabled", "enabled-runtime")
            )
        except UnitError:
            active = False
            enabled = False
    return {
        "installed": installed,
        "active": active,
        "enabled": enabled,
        "path": str(path),
    }
