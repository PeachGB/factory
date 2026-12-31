"""Bubblewrap command runner: every command is contained by the OS, not by parsing."""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import proc
from .contracts import Access, CommandResult

# Fixed, secret-free environment presented to every command.  The shell adds
# PWD/SHLVL/_ itself.
CHILD_ENV: dict[str, str] = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/tmp/home",
    "LANG": "C.UTF-8",
    "TERM": "dumb",
    "CI": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}

_BWRAP_FLAGS = (
    "--unshare-all",
    "--unshare-user",
    "--disable-userns",
    "--die-with-parent",
    "--new-session",
    "--clearenv",
    "--cap-drop",
    "ALL",
)
_TRUNCATION_MARK = "\n[... truncated ...]\n"
_HOST_PATH = "/usr/bin:/bin"
# Existing top-level directories in the sandbox root.  Only these have host
# contents visible recursively; /tmp and /tmp/home are fresh tmpfs mounts.
_SANDBOX_ROOTS = {
    "/", "/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64",
    "/proc", "/dev", "/tmp", "/tmp/home",
}
_RECURSIVE_ROOTS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/proc", "/dev")


@dataclass(frozen=True)
class SandboxSettings:
    """The subset of configuration the runner needs (same fields as sandbox config)."""

    mode: str = "required"
    network: bool = False
    extra_ro_paths: tuple[str, ...] = ()
    command_timeout_s: int = 600
    max_output_chars: int = 30_000


@dataclass(frozen=True)
class Prepared:
    """Downloaded dependencies. Commands see them as their own files, and what they write there is thrown away."""

    home: Path
    trees: tuple[tuple[str, Path], ...] = ()     # folder of the project it belongs to, and the files


def _identity(text: str) -> str:
    return text


def _cap_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNCATION_MARK):
        return _TRUNCATION_MARK[:limit]
    keep = limit - len(_TRUNCATION_MARK)
    head = (keep + 1) // 2
    tail = keep - head
    return text[:head] + _TRUNCATION_MARK + (text[-tail:] if tail else "")


def _is_same_or_ancestor(path: str, target: str) -> bool:
    path = path.rstrip("/") or "/"
    target = target.rstrip("/") or "/"
    if path == "/":
        return True
    return path == target or target.startswith(path + "/")


def _overlaps(path: str, target: str) -> bool:
    return _is_same_or_ancestor(path, target) or _is_same_or_ancestor(target, path)


def _host_home() -> str:
    return os.path.realpath(os.environ.get("HOME") or os.path.expanduser("~"))


def _host_config_dir() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_host_home(), ".config")
    return os.path.realpath(os.path.join(os.path.expanduser(xdg), "factory-graph"))


class SandboxRunner:
    """Run one shell command at a time under bubblewrap, or unsandboxed when mode is off."""

    def __init__(
        self,
        settings: Any,
        state_dir: str | Path,
        redact: Callable[[str], str] | None = None,
        *,
        bwrap: str = "bwrap",
        prepared: Callable[[Path], Prepared | None] | None = None,
    ) -> None:
        self.mode = str(settings.mode)
        if self.mode not in ("required", "off"):
            raise ValueError(f"invalid sandbox mode: {self.mode!r}")
        self.network = bool(settings.network)
        self.command_timeout_s = int(settings.command_timeout_s)
        self.max_output_chars = int(settings.max_output_chars)
        if self.command_timeout_s <= 0:
            raise ValueError("command_timeout_s must be positive")
        if self.max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")
        self.redact = redact or _identity
        self.state_dir = os.path.realpath(os.fspath(state_dir))
        self._bwrap = bwrap
        self._prepared = prepared
        self._extra_paths = self._validate_extra_paths(tuple(str(p) for p in settings.extra_ro_paths))
        self._overlay: bool | None = None
        self._checked = False
        self._ready_error: str | None = None

    def _validate_extra_paths(self, raw_paths: tuple[str, ...]) -> tuple[str, ...]:
        home = _host_home()
        restricted = [self.state_dir, _host_config_dir()]
        configured = os.environ.get("FACTORY_GRAPH_CONFIG")
        if configured:
            restricted.append(os.path.realpath(os.path.dirname(
                os.path.abspath(os.path.expanduser(configured)),
            )))
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if runtime:
            restricted.append(os.path.realpath(os.path.expanduser(runtime)))
        result: list[str] = []
        for raw in raw_paths:
            if raw == "~" or raw.startswith("~/"):
                expanded = home + raw[1:]
            elif raw.startswith("/"):
                expanded = raw
            else:
                raise ValueError(f"extra_ro_paths entry must be absolute: {raw!r}")
            expanded = os.path.normpath(expanded)
            real = os.path.realpath(expanded)
            if real == "/" or _is_same_or_ancestor(real, home):
                raise ValueError(
                    f"extra_ro_paths entry {raw!r} must not equal or contain "
                    "the home directory, the config directory, the state directory, "
                    "the runtime directory or /"
                )
            for target in restricted:
                if _overlaps(real, target):
                    raise ValueError(
                        f"extra_ro_paths entry {raw!r} must not equal, contain or be inside "
                        "the config directory, the state directory or the runtime directory"
                    )
            result.append(expanded)
        return tuple(result)

    def _child_env(self) -> dict[str, str]:
        """CHILD_ENV, with the bin directories of the configured toolchains on PATH."""
        bins = [p for p in self._extra_paths if os.path.basename(p) == "bin"]
        bins += [f"{p}/bin" for p in self._extra_paths if os.path.isdir(f"{p}/bin")]
        return {**CHILD_ENV, "PATH": ":".join([*bins, CHILD_ENV["PATH"]])}

    def _bwrap_bin(self) -> str | None:
        if os.path.isabs(self._bwrap):
            return self._bwrap if os.path.isfile(self._bwrap) and os.access(self._bwrap, os.X_OK) else None
        return shutil.which(self._bwrap)

    def _supports_overlay(self, bwrap_bin: str) -> bool:
        if self._overlay is None:
            res = proc.run(
                [bwrap_bin, "--help"], env={"PATH": _HOST_PATH}, timeout_s=5.0, max_output=200_000,
            )
            if res.exit_code != 0:
                return False            # cut short: the next command asks again
            self._overlay = b"--overlay-src" in res.stdout and b"--tmp-overlay" in res.stdout
        return self._overlay

    def _finish_output(self, data: bytes) -> str:
        text = self.redact(data.decode("utf-8", errors="replace"))
        return _cap_text(text, self.max_output_chars)

    def _finish_error(self, text: str | None) -> str | None:
        if text is None:
            return None
        return _cap_text(self.redact(text), min(self.max_output_chars, 4000))

    def _run_process(
        self, argv: list[str], *, env: dict[str, str], cwd: Path | None, timeout_s: float,
        on_output: Callable[[bytes], None] | None = None,
    ) -> CommandResult:
        max_bytes = max(self.max_output_chars * 4, 4096)
        try:
            res = proc.run(
                argv,
                env=env,
                cwd=cwd,
                timeout_s=timeout_s,
                max_output=max_bytes,
                merge_stderr=True,
                on_stdout=on_output,
            )
        except OSError as exc:
            return CommandResult(exit_code=None, output="", error=self._finish_error(f"cannot start command: {exc}"))
        output = self._finish_output(res.stdout)
        if res.timed_out:
            return CommandResult(exit_code=None, output=output, timed_out=True, error=None)
        return CommandResult(exit_code=res.exit_code, output=output, timed_out=False, error=None)

    def _exists_in_sandbox(self, path: str, known: set[str]) -> bool:
        if path in known or path in _SANDBOX_ROOTS:
            return True
        return any(path == root or path.startswith(root + "/") for root in _RECURSIVE_ROOTS)

    def _add_parents(self, args: list[str], dest: str, known: set[str]) -> None:
        parent = os.path.dirname(dest)
        chain: list[str] = []
        while parent not in ("", "/") and not self._exists_in_sandbox(parent, known):
            chain.append(parent)
            parent = os.path.dirname(parent)
        for item in reversed(chain):
            args += ["--dir", item, "--chmod", "0555", item]
            known.add(item)

    def _build_argv(
        self, bwrap_bin: str, command: str, cwd: Path, access: Access, *, download_to: Path | None = None,
    ) -> list[str]:
        """`download_to` is only for prepare(): that one command has network and keeps its home folder."""
        network = self.network or download_to is not None
        args = [bwrap_bin, *_BWRAP_FLAGS[:1]]
        if network:
            args.append("--share-net")
        args += list(_BWRAP_FLAGS[1:])
        known: set[str] = set(_SANDBOX_ROOTS)
        for path in ("/usr", "/etc"):
            if os.path.lexists(path):
                args += ["--ro-bind", path, path]
        for path in ("/bin", "/sbin", "/lib", "/lib64"):
            if os.path.islink(path):
                args += ["--symlink", os.readlink(path), path]
            elif os.path.isdir(path):
                args += ["--ro-bind", path, path]
        args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        ready = None
        if download_to is None and self._prepared is not None and self._supports_overlay(bwrap_bin):
            ready = self._prepared(cwd)
        if download_to is not None:
            args += ["--bind", str(download_to), "/tmp/home"]
        elif ready is not None:
            args += ["--overlay-src", str(ready.home), "--tmp-overlay", "/tmp/home"]
            if not network:                     # else uv asks for its index again once the download is some minutes old
                args += ["--setenv", "UV_OFFLINE", "1", "--setenv", "CARGO_NET_OFFLINE", "true"]
        else:
            args += ["--tmpfs", "/tmp/home"]
        if network:
            self._add_resolv(args, known)
        for extra in self._extra_paths:
            self._add_parents(args, extra, known)
            args += ["--ro-bind", extra, extra]
        cwd_text = str(cwd)
        self._add_parents(args, cwd_text, known)
        if access is Access.WRITE:
            args += ["--bind", cwd_text, cwd_text]
        elif self._supports_overlay(bwrap_bin):
            args += ["--overlay-src", cwd_text, "--tmp-overlay", cwd_text]
        else:
            args += ["--ro-bind", cwd_text, cwd_text]
        git_entry = cwd / ".git"
        if os.path.islink(git_entry):
            pass
        elif os.path.isfile(git_entry) or os.path.isdir(git_entry):
            args += ["--ro-bind", str(git_entry), str(git_entry)]
        for folder, files in ready.trees if ready is not None else ():
            place = cwd / folder / "node_modules"
            if not os.path.lexists(place) or (place.is_dir() and not place.is_symlink()):
                args += ["--overlay-src", str(files), "--tmp-overlay", str(place)]
        args.append("--chdir")
        args.append(cwd_text)
        for name, value in self._child_env().items():
            args += ["--setenv", name, value]
        args += ["--", "/bin/sh", "-c", command]
        return args

    def _add_resolv(self, args: list[str], known: set[str]) -> None:
        resolv = Path("/etc/resolv.conf")
        if not resolv.exists():
            return
        target = os.path.realpath(resolv)
        if target == str(resolv) or target.startswith("/etc/"):
            return
        if not os.path.isfile(target):
            return
        self._add_parents(args, target, known)
        args += ["--ro-bind", target, target]

    def _run_sandboxed(
        self, bwrap_bin: str, command: str, cwd: Path, access: Access, timeout_s: float,
    ) -> CommandResult:
        if "\x00" in command:
            return CommandResult(exit_code=None, output="", error="command contains a NUL byte")
        args = self._build_argv(bwrap_bin, command, cwd, access)
        return self._run_process(args, env={"PATH": _HOST_PATH}, cwd=None, timeout_s=timeout_s)

    def _probe(self) -> CommandResult:
        bwrap_bin = self._bwrap_bin()
        if not bwrap_bin:
            return CommandResult(
                exit_code=None, output="",
                error=self._finish_error(
                    "bubblewrap (bwrap) is not available; sandbox mode is 'required'"
                ),
            )
        timeout = min(float(self.command_timeout_s), 10.0)
        with tempfile.TemporaryDirectory(prefix="factory-graph-selftest-") as temp:
            cwd = Path(os.path.realpath(temp))
            for access, label in ((Access.WRITE, "write"), (Access.VERIFY, "verify")):
                res = self._run_sandboxed(bwrap_bin, "exit 0", cwd, access, timeout)
                if res.exit_code != 0:
                    if res.timed_out:
                        detail = "timed out"
                    else:
                        tail = res.output[-400:]
                        detail = res.error or f"exit {res.exit_code}: {tail}"
                    return CommandResult(
                        exit_code=None, output=res.output, timed_out=res.timed_out,
                        error=self._finish_error(f"sandbox self-test failed ({label}): {detail}"),
                    )
        return CommandResult(
            exit_code=0, output="sandbox self-test passed (bwrap write and verify mounts)",
            timed_out=False, error=None,
        )

    def self_test(self) -> CommandResult:
        """Used by `doctor`: verify bubblewrap and the sandbox mounts work."""
        if self.mode == "off":
            self._checked = True
            self._ready_error = None
            return CommandResult(
                exit_code=0,
                output="sandbox mode is off: commands run unsandboxed and VERIFY is refused",
                timed_out=False,
                error=None,
            )
        result = self._probe()
        # Only a passed self-test is remembered.  A failure may be fixed while
        # this worker is still running, so the next run probes again.
        self._checked = result.exit_code == 0 and result.error is None
        self._ready_error = result.error if self._checked else None
        return result

    def _ready(self) -> str | None:
        if self._checked:
            return self._ready_error
        if self.mode == "off":
            self._checked = True
            self._ready_error = None
            return None
        result = self._probe()
        if result.exit_code == 0 and result.error is None:
            self._checked = True
            self._ready_error = None
            return None
        return result.error

    def prepare(self, command: str, cwd: Path, home: Path, timeout_s: float) -> CommandResult:
        """Run a command of rescue.RECIPES with network, once, keeping what it downloads in `home`."""
        bwrap_bin = self._bwrap_bin()
        if self.mode != "required" or not bwrap_bin:
            return CommandResult(exit_code=None, output="", error="dependencies need the sandbox")
        if not self._supports_overlay(bwrap_bin):
            return CommandResult(
                exit_code=None, output="", error="this version of bubblewrap has no overlays; update it (0.11 or later)",
            )
        error = self._ready()
        if error is not None:
            return CommandResult(exit_code=None, output="", error=error)
        cwd = Path(os.path.realpath(cwd))
        args = self._build_argv(bwrap_bin, command, cwd, Access.WRITE, download_to=Path(os.path.realpath(home)))
        return self._run_process(args, env={"PATH": _HOST_PATH}, cwd=None, timeout_s=timeout_s)

    def argv(
        self,
        command: str,
        cwd: str | Path,
        access: Access,
    ) -> list[str]:
        """The exact argv run() uses, so a caller can stream the process itself."""
        if access is Access.READ:
            raise ValueError("access 'read' does not allow running commands")
        if not isinstance(command, str):
            raise ValueError("command must be a string")
        if "\x00" in command:
            raise ValueError("command contains a NUL byte")
        cwd_path = Path(os.path.realpath(os.fspath(cwd)))
        if not cwd_path.is_dir():
            raise ValueError("working directory does not exist")
        if self.mode == "off":
            if access is Access.VERIFY:
                raise ValueError(
                    "sandbox mode is 'off': cannot discard writes for verify access"
                )
            return ["/bin/sh", "-c", command]
        bwrap_bin = self._bwrap_bin()
        if not bwrap_bin:
            raise ValueError(
                "bubblewrap (bwrap) is not available; sandbox mode is 'required'"
            )
        return self._build_argv(bwrap_bin, command, cwd_path, access)

    def run(
        self,
        command: str,
        cwd: str | Path,
        access: Access,
        timeout_s: float | None = None,
        on_output: Callable[[bytes], None] | None = None,
    ) -> CommandResult:
        """Run `/bin/sh -c command` in `cwd`. Never falls back to running unsandboxed. `on_output` gets the output
        as it comes, not redacted."""
        if access is Access.READ:
            return CommandResult(
                exit_code=None, output="",
                error="access 'read' does not allow running commands",
            )
        if not isinstance(command, str):
            return CommandResult(exit_code=None, output="", error="command must be a string")
        # The configured limit is a ceiling: a role's own (much longer) timeout must not lift it.
        limit = float(self.command_timeout_s)
        timeout = limit if timeout_s is None else min(float(timeout_s), limit)
        if timeout <= 0:
            return CommandResult(exit_code=None, output="", error="timeout must be positive")
        cwd_path = Path(os.path.realpath(os.fspath(cwd)))
        if not cwd_path.is_dir():
            return CommandResult(
                exit_code=None, output="", error=self._finish_error("working directory does not exist")
            )
        if self.mode == "required":
            error = self._ready()
            if error is not None:
                return CommandResult(exit_code=None, output="", error=error)
        try:
            args = self.argv(command, cwd_path, access)
        except ValueError as exc:
            return CommandResult(
                exit_code=None, output="", error=self._finish_error(str(exc)),
            )
        if self.mode == "off":
            return self._run_process(
                args, env=self._child_env(), cwd=cwd_path, timeout_s=timeout, on_output=on_output,
            )
        return self._run_process(
            args, env={"PATH": _HOST_PATH}, cwd=None, timeout_s=timeout, on_output=on_output,
        )
