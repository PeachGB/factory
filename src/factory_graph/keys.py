"""Key storage: the system keyring (libsecret) with a 0600 env-file fallback."""
from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import proc

_TIMEOUT_S = 20.0
_PROBE_TIMEOUT_S = 5.0
_BUS_TIMEOUT_S = 5.0
_MAX_OUTPUT = 64 * 1024
_APP = "factory-graph"
_SERVICE = "org.freedesktop.secrets"
_PROBE_NAME = "FACTORY_GRAPH_KEYRING_PROBE"
_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_ENV_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class KeyValidationError(ValueError):
    """A key name or value does not follow the API rules. `reason` is API data."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class KeyStoreError(RuntimeError):
    """A key store failed. Messages never contain a key value."""

    reason = "store_failed"


def validate_name(name: str) -> str:
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise KeyValidationError(
            "unknown_name", "key name must match [A-Z][A-Z0-9_]{0,63}",
        )
    return name


def validate_value(value: str) -> str:
    if (
        not isinstance(value, str)
        or not 8 <= len(value) <= 4096
        or any(ch < "!" or ch > "~" for ch in value)
    ):
        raise KeyValidationError(
            "bad_value",
            "key value must be 8 to 4096 printable ASCII characters without spaces",
        )
    return value


def _clean_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME") or os.path.expanduser("~"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    for name in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def _run(
    argv: Sequence[str], env: Mapping[str, str], timeout_s: float,
    stdin: bytes | None = None,
) -> proc.ProcResult:
    try:
        return proc.run(
            argv, env=env, timeout_s=timeout_s, max_output=_MAX_OUTPUT, stdin=stdin,
        )
    except OSError:
        raise KeyStoreError("could not start key store helper") from None


@runtime_checkable
class KeyStore(Protocol):
    name: str

    def available(self) -> bool: ...

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> None: ...

    def clear(self, key: str) -> None: ...


class SecretToolStore:
    name = "keyring"

    @staticmethod
    def _attrs(key: str) -> list[str]:
        return ["application", _APP, "key", key]

    @staticmethod
    def _binary(env: Mapping[str, str]) -> str | None:
        return shutil.which("secret-tool", path=env["PATH"])

    def _gdbus_has_service(self, gdbus: str, env: Mapping[str, str]) -> bool:
        for method in ("ListNames", "ListActivatableNames"):
            result = _run(
                [
                    gdbus, "call", "--session",
                    "--dest", "org.freedesktop.DBus",
                    "--object-path", "/org/freedesktop/DBus",
                    "--method", f"org.freedesktop.DBus.{method}",
                ],
                env, _BUS_TIMEOUT_S,
            )
            if result.timed_out:
                return False
            if result.exit_code == 0 and _SERVICE.encode("ascii") in result.stdout:
                return True
        return False

    def available(self) -> bool:
        env = _clean_env()
        binary = self._binary(env)
        if binary is None:
            return False
        try:
            busctl = shutil.which("busctl", path=env["PATH"])
            if busctl is not None:
                result = _run(
                    [busctl, "--user", "list", "--no-legend"], env, _BUS_TIMEOUT_S,
                )
                if not result.timed_out and result.exit_code == 0:
                    return _SERVICE.encode("ascii") in result.stdout
                gdbus = shutil.which("gdbus", path=env["PATH"])
                return (
                    self._gdbus_has_service(gdbus, env) if gdbus is not None else False
                )
            gdbus = shutil.which("gdbus", path=env["PATH"])
            if gdbus is not None:
                return self._gdbus_has_service(gdbus, env)
            probe = _run(
                [binary, "lookup", *self._attrs(_PROBE_NAME)], env, _PROBE_TIMEOUT_S,
            )
            return not probe.timed_out and probe.exit_code == 0
        except KeyStoreError:
            return False

    def get(self, key: str) -> str | None:
        env = _clean_env()
        binary = self._binary(env)
        if binary is None:
            return None
        result = _run([binary, "lookup", *self._attrs(key)], env, _TIMEOUT_S)
        if result.timed_out or result.exit_code != 0:
            return None
        text = result.stdout.decode("utf-8", "replace").rstrip("\r\n")
        return text or None

    def set(self, key: str, value: str) -> None:
        key = validate_name(key)
        value = validate_value(value)
        env = _clean_env()
        binary = self._binary(env)
        if binary is None:
            raise KeyStoreError("secret-tool is not available")
        argv = [binary, "store", f"--label={_APP}: {key}", *self._attrs(key)]
        result = _run(argv, env, _TIMEOUT_S, stdin=value.encode("ascii"))
        if result.timed_out:
            raise KeyStoreError("secret-tool store timed out")
        if result.exit_code != 0:
            raise KeyStoreError(
                f"secret-tool store failed with exit code {result.exit_code}",
            )

    def clear(self, key: str) -> None:
        key = validate_name(key)
        env = _clean_env()
        binary = self._binary(env)
        if binary is None or not self.available():
            return
        result = _run([binary, "clear", *self._attrs(key)], env, _TIMEOUT_S)
        if result.timed_out:
            raise KeyStoreError("secret-tool clear timed out")
        if result.exit_code != 0:
            raise KeyStoreError(
                f"secret-tool clear failed with exit code {result.exit_code}",
            )


def _parse_assignment(line: str) -> tuple[str, str] | None:
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export "):
        text = text[len("export "):].lstrip()
    if "=" not in text:
        return None
    name, _, raw = text.partition("=")
    name = name.strip()
    if _NAME_RE.fullmatch(name) is None:
        return None
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return name, value


def _update_text(text: str, name: str, value: str | None) -> str | None:
    out: list[str] = []
    replaced = False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        parsed = _parse_assignment(body)
        if parsed is not None and parsed[0] == name:
            if value is not None and not replaced:
                out.append(f"{name}={value}{ending}")
                replaced = True
            continue
        out.append(line)
    if value is not None and not replaced:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] += "\n"
        out.append(f"{name}={value}\n")
    updated = "".join(out)
    return updated if updated != text else None


class EnvFileStore:
    name = "env-file"

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def _check_stat(self, st: os.stat_result) -> None:
        if not stat.S_ISREG(st.st_mode):
            raise KeyStoreError("env file is not a regular file")
        if st.st_nlink != 1:
            raise KeyStoreError("env file must not be linked")
        if st.st_uid != os.geteuid():
            raise KeyStoreError("env file is owned by another user")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise KeyStoreError("env file must have mode 0600")

    def _read_text(self) -> str | None:
        try:
            fd = os.open(self.path, _ENV_FLAGS)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise KeyStoreError("env file must not be a symlink") from None
            raise KeyStoreError("cannot open env file") from None
        try:
            self._check_stat(os.fstat(fd))
            chunks: list[bytes] = []
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
        except OSError:
            raise KeyStoreError("cannot read env file") from None
        finally:
            os.close(fd)
        return b"".join(chunks).decode("utf-8", "surrogateescape")

    def _atomic_write(self, text: str) -> None:
        parent = self.path.parent
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise KeyStoreError("cannot create the config directory") from None
        data = text.encode("utf-8", "surrogateescape")
        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".env-", dir=str(parent))
        except OSError:
            raise KeyStoreError("cannot write the env file") from None
        try:
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, self.path)
            tmp_name = None
        except OSError:
            raise KeyStoreError("cannot write the env file") from None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def available(self) -> bool:
        try:
            self._read_text()
        except (KeyStoreError, OSError):
            return False
        return True

    def get(self, key: str) -> str | None:
        text = self._read_text()
        if text is None:
            return None
        found: str | None = None
        for line in text.splitlines():
            parsed = _parse_assignment(line)
            if parsed is not None and parsed[0] == key:
                found = parsed[1]
        return found or None

    def set(self, key: str, value: str) -> None:
        key = validate_name(key)
        value = validate_value(value)
        updated = _update_text(self._read_text() or "", key, value)
        if updated is not None:
            self._atomic_write(updated)

    def clear(self, key: str) -> None:
        key = validate_name(key)
        text = self._read_text()
        if text is None:
            return
        updated = _update_text(text, key, None)
        if updated is not None:
            self._atomic_write(updated)


def default_stores(config_dir: str | os.PathLike[str]) -> tuple[KeyStore, ...]:
    return (SecretToolStore(), EnvFileStore(Path(config_dir) / "env"))


def load_keys(names: Iterable[str], stores: Sequence[KeyStore]) -> dict[str, str]:
    result: dict[str, str] = {}
    available = [store.available() for store in stores]
    for name in names:
        if name in result:
            continue
        for store, usable in zip(stores, available):
            if not usable:
                continue
            value = store.get(name)
            if value:
                result[name] = value
                break
    return result


class KeyRing:
    def __init__(self, stores: Sequence[KeyStore]) -> None:
        self.stores = tuple(stores)

    @classmethod
    def default_stores(cls, config_dir: str | os.PathLike[str]) -> "KeyRing":
        return cls(default_stores(config_dir))

    def set_key(self, name: str, value: str) -> str:
        name = validate_name(name)
        value = validate_value(value)
        ordered = sorted(
            self.stores,
            key=lambda store: (
                0 if store.name == "keyring" else 1 if store.name == "env-file" else 2
            ),
        )
        for store in ordered:
            if store.available():
                store.set(name, value)
                return store.name
        raise KeyStoreError("no key store is available")

    def clear_key(self, name: str) -> None:
        name = validate_name(name)
        errors: list[str] = []
        for store in self.stores:
            try:
                store.clear(name)
            except Exception as exc:
                errors.append(f"{store.name}: {exc}")
        if errors:
            raise KeyStoreError(
                "could not clear the key from every store: " + "; ".join(errors),
            )

    def present(self, name: str) -> str | None:
        name = validate_name(name)
        for store in self.stores:
            if not store.available():
                continue
            if store.get(name):
                return store.name
        return None

    def get(self, name: str) -> str | None:
        name = validate_name(name)
        for store in self.stores:
            if not store.available():
                continue
            value = store.get(name)
            if value:
                return value
        return None
