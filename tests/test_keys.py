from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from factory_graph import keys
from factory_graph.keys import (
    EnvFileStore,
    KeyRing,
    KeyStoreError,
    KeyValidationError,
    SecretToolStore,
    default_stores,
    load_keys,
    validate_name,
    validate_value,
)
from factory_graph.secrets import SecretStore

_FAKE_SECRET_TOOL = r'''
import hashlib, json, os, sys, time
state = __STATE__
os.makedirs(state, exist_ok=True)
args = sys.argv[1:]
cmd = args[0] if args else ""
rest = args[1:]
attrs = {}
i = 0
while i < len(rest):
    token = rest[i]
    if token.startswith("--label="):
        i += 1
        continue
    if token == "--label":
        i += 2
        continue
    if token.startswith("--"):
        i += 1
        continue
    if i + 1 < len(rest):
        attrs[token] = rest[i + 1]
        i += 2
    else:
        i += 1
stdin = b""
if cmd == "store":
    stdin = sys.stdin.buffer.read()
stdin_sha = hashlib.sha256(stdin).hexdigest()
with open(os.path.join(state, "calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({
        "argv": args, "env": dict(os.environ), "stdin_sha": stdin_sha,
    }) + "\n")
key = attrs.get("application", "") + "|" + attrs.get("key", "")
secrets_path = os.path.join(state, "secrets.json")
def load():
    try:
        with open(secrets_path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {}
def save(data):
    with open(secrets_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
if cmd == "store":
    if os.path.exists(os.path.join(state, "sleep")):
        time.sleep(5)
    if os.path.exists(os.path.join(state, "fail_store")):
        sys.stderr.write("store error: " + stdin.decode("utf-8", "replace"))
        sys.exit(1)
    data = load()
    data[key] = stdin.decode("utf-8")
    save(data)
    sys.exit(0)
if cmd == "lookup":
    if os.path.exists(os.path.join(state, "sleep")):
        time.sleep(5)
    if os.path.exists(os.path.join(state, "fail_lookup")):
        sys.stderr.write("lookup error")
        sys.exit(1)
    value = load().get(key)
    if value is not None:
        sys.stdout.write(value)
    sys.exit(0)
if cmd == "clear":
    if os.path.exists(os.path.join(state, "sleep")):
        time.sleep(5)
    if os.path.exists(os.path.join(state, "fail_clear")):
        sys.stderr.write("clear error")
        sys.exit(1)
    data = load()
    data.pop(key, None)
    save(data)
    sys.exit(0)
sys.stderr.write("unknown command")
sys.exit(2)
'''

_FAKE_BUSCTL = r'''
import json, os, sys
state = __STATE__
with open(os.path.join(state, "busctl_calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ)}) + "\n")
if os.path.exists(os.path.join(state, "bus_fail")):
    sys.stderr.write("bus error")
    sys.exit(1)
path = os.path.join(state, "bus_services.txt")
if os.path.exists(path):
    with open(path, encoding="utf-8") as handle:
        sys.stdout.write(handle.read())
sys.exit(0)
'''

_FAKE_GDBUS = r'''
import json, os, sys
state = __STATE__
args = sys.argv[1:]
with open(os.path.join(state, "gdbus_calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": args, "env": dict(os.environ)}) + "\n")
if os.path.exists(os.path.join(state, "gdbus_fail")):
    sys.stderr.write("gdbus error")
    sys.exit(1)
method = args[-1].rsplit(".", 1)[-1]
files = {"ListNames": "active_names.txt", "ListActivatableNames": "activatable_names.txt"}
names = []
path = os.path.join(state, files.get(method, ""))
if method in files and os.path.exists(path):
    with open(path, encoding="utf-8") as handle:
        names = [line.strip() for line in handle if line.strip()]
sys.stdout.write("([" + ", ".join(repr(name) for name in names) + "],)\n")
sys.exit(0)
'''


def _install(path: Path, template: str, state: Path) -> None:
    path.write_text(
        f"#!{sys.executable}\n" + template.replace("__STATE__", repr(str(state))),
        encoding="utf-8",
    )
    path.chmod(0o755)


@dataclass
class Isolation:
    tmp_path: Path
    bin_dir: Path
    state_dir: Path
    home: Path

    def secret_tool(self) -> None:
        _install(
            self.bin_dir / "secret-tool", _FAKE_SECRET_TOOL, self.state_dir,
        )

    def busctl(self) -> None:
        _install(self.bin_dir / "busctl", _FAKE_BUSCTL, self.state_dir)

    def gdbus(self) -> None:
        _install(self.bin_dir / "gdbus", _FAKE_GDBUS, self.state_dir)

    def bus_services(self, names: list[str]) -> None:
        (self.state_dir / "bus_services.txt").write_text(
            "".join(f"{name} - - - -\n" for name in names), encoding="utf-8",
        )

    def gdbus_names(self, filename: str, names: list[str]) -> None:
        (self.state_dir / filename).write_text(
            "".join(f"{name}\n" for name in names), encoding="utf-8",
        )

    def calls(self) -> list[dict]:
        path = self.state_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def busctl_calls(self) -> list[dict]:
        path = self.state_dir / "busctl_calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def gdbus_calls(self) -> list[dict]:
        path = self.state_dir / "gdbus_calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Isolation:
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    home = tmp_path / "home"
    for directory in (bin_dir, state_dir, home):
        directory.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    return Isolation(tmp_path, bin_dir, state_dir, home)


def _attrs(call: dict) -> dict[str, str]:
    args = call["argv"]
    result: dict[str, str] = {}
    index = 1
    while index < len(args):
        token = args[index]
        if token.startswith("--label="):
            index += 1
            continue
        if token == "--label":
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        if index + 1 < len(args):
            result[token] = args[index + 1]
            index += 2
        else:
            index += 1
    return result


def test_validate_name_and_value() -> None:
    assert validate_name("A") == "A"
    assert validate_name("OPENCODE_API_KEY") == "OPENCODE_API_KEY"
    assert validate_name("A" + "1_" * 31 + "X") == "A" + "1_" * 31 + "X"
    for bad in ("", "lower", "1KEY", "_KEY", "KEY-1", "KEY NAME", "A" * 65, "KEY\n"):
        with pytest.raises(KeyValidationError) as excinfo:
            validate_name(bad)
        assert excinfo.value.reason == "unknown_name"
    assert validate_value("12345678") == "12345678"
    assert validate_value("!" * 4096) == "!" * 4096
    assert validate_value("aB3!~xyz") == "aB3!~xyz"
    for bad in ("1234567", "a" * 4097, "has space", "tab\tvalue", "line\nvalue", "caf\u00e9value", "del\x7fvalue"):
        with pytest.raises(KeyValidationError) as excinfo:
            validate_value(bad)
        assert excinfo.value.reason == "bad_value"


def test_secret_tool_roundtrip_uses_stdin_and_clean_env(
    isolated: Isolation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.bus_services(["org.freedesktop.secrets"])
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/fake-bus")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(isolated.tmp_path / "run"))
    monkeypatch.setenv("OUTSIDE_SECRET", "must-not-be-passed")
    store = SecretToolStore()
    value = "canary-secret-value-123"
    store.set("OPENCODE_API_KEY", value)

    calls = isolated.calls()
    assert len(calls) == 1
    call = calls[0]
    assert call["argv"][0] == "store"
    assert _attrs(call) == {"application": "factory-graph", "key": "OPENCODE_API_KEY"}
    assert call["stdin_sha"] == hashlib.sha256(value.encode()).hexdigest()
    assert value not in json.dumps(call["argv"])
    assert value not in json.dumps(call["env"])
    assert "OUTSIDE_SECRET" not in call["env"]
    assert set(call["env"]) == {
        "PATH", "HOME", "LANG", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
    }
    log_text = (isolated.state_dir / "calls.jsonl").read_text()
    assert value not in log_text

    assert store.get("OPENCODE_API_KEY") == value
    assert store.get("MISSING_KEY") is None
    assert isolated.calls()[1]["argv"][0] == "lookup"
    assert _attrs(isolated.calls()[1]) == {
        "application": "factory-graph", "key": "OPENCODE_API_KEY",
    }

    store.clear("OPENCODE_API_KEY")
    assert store.get("OPENCODE_API_KEY") is None
    assert any(call["argv"][0] == "clear" for call in isolated.calls())
    clear_call = next(call for call in isolated.calls() if call["argv"][0] == "clear")
    assert _attrs(clear_call) == {
        "application": "factory-graph", "key": "OPENCODE_API_KEY",
    }


def test_secret_tool_unavailable_without_binary(isolated: Isolation) -> None:
    store = SecretToolStore()
    value = "canary-secret-value-123"
    assert store.available() is False
    assert store.get("OPENCODE_API_KEY") is None
    with pytest.raises(KeyStoreError) as excinfo:
        store.set("OPENCODE_API_KEY", value)
    assert value not in str(excinfo.value)
    store.clear("OPENCODE_API_KEY")


def test_secret_tool_availability_uses_busctl(isolated: Isolation) -> None:
    isolated.secret_tool()
    isolated.busctl()
    store = SecretToolStore()
    isolated.bus_services(["org.freedesktop.secrets"])
    assert store.available() is True
    calls = isolated.busctl_calls()
    assert len(calls) == 1
    assert "--user" in calls[0]["argv"]
    assert "list" in calls[0]["argv"]
    # busctl answered, so there was no lookup probe or other secret-tool call.
    assert isolated.calls() == []

    isolated.bus_services(["org.kde.secretservicecompat (activatable)"])
    assert store.available() is False
    assert isolated.calls() == []

    isolated.bus_services(["org.freedesktop.secrets"])
    (isolated.state_dir / "bus_fail").write_text("x")
    assert store.available() is False


def test_secret_tool_availability_uses_gdbus(isolated: Isolation) -> None:
    isolated.secret_tool()
    isolated.gdbus()
    store = SecretToolStore()
    isolated.gdbus_names("active_names.txt", ["org.freedesktop.DBus"])
    isolated.gdbus_names("activatable_names.txt", ["org.freedesktop.secrets"])
    assert store.available() is True
    methods = [call["argv"][-1] for call in isolated.gdbus_calls()]
    assert methods == [
        "org.freedesktop.DBus.ListNames",
        "org.freedesktop.DBus.ListActivatableNames",
    ]

    isolated.gdbus_names("activatable_names.txt", [])
    isolated.gdbus_names("active_names.txt", ["org.freedesktop.secrets"])
    assert store.available() is True
    assert [
        call["argv"][-1] for call in isolated.gdbus_calls()
    ][-1] == "org.freedesktop.DBus.ListNames"

    isolated.gdbus_names("active_names.txt", [])
    assert store.available() is False


def test_secret_tool_busctl_failure_falls_back_to_gdbus(isolated: Isolation) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.gdbus()
    (isolated.state_dir / "bus_fail").write_text("x")
    isolated.gdbus_names("active_names.txt", ["org.freedesktop.secrets"])
    assert SecretToolStore().available() is True


def test_secret_tool_availability_probe_without_bus_tools(
    isolated: Isolation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated.secret_tool()
    store = SecretToolStore()
    assert store.available() is True
    calls = isolated.calls()
    assert len(calls) == 1
    assert calls[0]["argv"][0] == "lookup"
    assert _attrs(calls[0]) == {
        "application": "factory-graph", "key": keys._PROBE_NAME,
    }

    (isolated.state_dir / "fail_lookup").write_text("x")
    assert store.available() is False

    (isolated.state_dir / "fail_lookup").unlink()
    (isolated.state_dir / "sleep").write_text("x")
    monkeypatch.setattr(keys, "_PROBE_TIMEOUT_S", 0.2)
    started = time.monotonic()
    assert store.available() is False
    assert time.monotonic() - started < 3


def test_secret_tool_failures_never_leak_value(
    isolated: Isolation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.bus_services(["org.freedesktop.secrets"])
    store = SecretToolStore()
    value = "canary-secret-value-123"
    (isolated.state_dir / "fail_store").write_text("x")
    with pytest.raises(KeyStoreError) as excinfo:
        store.set("OPENCODE_API_KEY", value)
    assert value not in str(excinfo.value)
    assert value not in repr(excinfo.value)

    monkeypatch.setattr(keys, "_TIMEOUT_S", 0.2)
    (isolated.state_dir / "sleep").write_text("x")
    started = time.monotonic()
    with pytest.raises(KeyStoreError) as excinfo:
        store.set("OPENCODE_API_KEY", value)
    assert value not in str(excinfo.value)
    assert time.monotonic() - started < 3
    assert store.get("OPENCODE_API_KEY") is None
    with pytest.raises(KeyStoreError):
        store.clear("OPENCODE_API_KEY")


def test_env_file_set_get_keep_comments_and_other_lines(isolated: Isolation) -> None:
    path = isolated.tmp_path / "config" / "env"
    path.parent.mkdir()
    path.write_text(
        "# my keys\n"
        "OTHER_KEY=other-value\n"
        "export TARGET_KEY=\"old-value\"\n"
        "# trailing comment\n",
    )
    path.chmod(0o600)
    store = EnvFileStore(path)
    assert store.available() is True
    assert store.get("OTHER_KEY") == "other-value"
    assert store.get("TARGET_KEY") == "old-value"

    store.set("TARGET_KEY", "new-value-123")
    assert path.read_text() == (
        "# my keys\n"
        "OTHER_KEY=other-value\n"
        "TARGET_KEY=new-value-123\n"
        "# trailing comment\n"
    )
    store.set("ADDED_KEY", "added-value-1")
    assert path.read_text().endswith("# trailing comment\nADDED_KEY=added-value-1\n")
    assert path.stat().st_mode & 0o777 == 0o600
    assert not [item for item in path.parent.iterdir() if item.name.startswith(".env-")]

    store.clear("TARGET_KEY")
    assert "TARGET_KEY" not in path.read_text()
    assert "# my keys\n" in path.read_text()
    assert "OTHER_KEY=other-value\n" in path.read_text()
    unchanged = path.read_text()
    store.clear("ABSENT_KEY")
    assert path.read_text() == unchanged


def test_env_file_creates_private_file_and_directory(isolated: Isolation) -> None:
    path = isolated.tmp_path / "new-config" / "env"
    store = EnvFileStore(path)
    assert store.get("ANY_KEY") is None
    assert store.available() is True
    store.set("ANY_KEY", "value-12345")
    assert path.read_text() == "ANY_KEY=value-12345\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert store.get("ANY_KEY") == "value-12345"


def test_env_file_parsing_accepts_hand_edited_forms(isolated: Isolation) -> None:
    path = isolated.tmp_path / "env"
    path.write_text(
        "# comment\n"
        "\n"
        "export EXPORTED_KEY=\"double quoted value\"\n"
        "SINGLE_KEY='single quoted value'\n"
        "PLAIN_KEY=plain-value\n"
        "SPACED_KEY = spaced-value  \n"
        "EXPANDED_KEY=literal-$HOME-no-expansion\n"
        "DUPLICATE_KEY=first-value\n"
        "DUPLICATE_KEY=second-value\n"
        "EMPTY_KEY=\n"
        "malformed line\n"
        "lower_key=ignored\n",
    )
    path.chmod(0o600)
    store = EnvFileStore(path)
    assert store.get("EXPORTED_KEY") == "double quoted value"
    assert store.get("SINGLE_KEY") == "single quoted value"
    assert store.get("PLAIN_KEY") == "plain-value"
    assert store.get("SPACED_KEY") == "spaced-value"
    assert store.get("EXPANDED_KEY") == "literal-$HOME-no-expansion"
    assert store.get("DUPLICATE_KEY") == "second-value"
    assert store.get("EMPTY_KEY") is None
    assert store.get("lower_key") is None
    assert store.get("MISSING_KEY") is None


def test_env_file_duplicates_are_collapsed_on_set(isolated: Isolation) -> None:
    path = isolated.tmp_path / "env"
    path.write_text("KEY=old-value-123\nOTHER=keep-value-123\nKEY=older-value-12\n")
    path.chmod(0o600)
    store = EnvFileStore(path)
    store.set("KEY", "new-value-123")
    assert path.read_text() == "KEY=new-value-123\nOTHER=keep-value-123\n"


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o700, 0o400])
def test_env_file_refuses_wrong_mode(isolated: Isolation, mode: int) -> None:
    path = isolated.tmp_path / "env"
    path.write_text("KEY=existing-value-123\n")
    path.chmod(mode)
    store = EnvFileStore(path)
    assert store.available() is False
    with pytest.raises(KeyStoreError):
        store.get("KEY")
    with pytest.raises(KeyStoreError):
        store.set("KEY", "new-value-123")
    with pytest.raises(KeyStoreError):
        store.clear("KEY")


def test_env_file_refuses_symlink(isolated: Isolation) -> None:
    target = isolated.tmp_path / "target"
    target.write_text("KEY=existing-value-123\n")
    target.chmod(0o600)
    link = isolated.tmp_path / "env"
    link.symlink_to(target)
    store = EnvFileStore(link)
    assert store.available() is False
    with pytest.raises(KeyStoreError):
        store.get("KEY")
    with pytest.raises(KeyStoreError):
        store.set("KEY", "new-value-123")
    with pytest.raises(KeyStoreError):
        store.clear("KEY")
    assert target.read_text() == "KEY=existing-value-123\n"


def test_env_file_refuses_hardlink(isolated: Isolation) -> None:
    real = isolated.tmp_path / "real"
    real.write_text("KEY=existing-value-123\n")
    real.chmod(0o600)
    link = isolated.tmp_path / "env"
    os.link(real, link)
    store = EnvFileStore(link)
    assert store.available() is False
    with pytest.raises(KeyStoreError):
        store.get("KEY")


def test_env_file_refuses_foreign_owner(
    isolated: Isolation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolated.tmp_path / "env"
    path.write_text("KEY=existing-value-123\n")
    path.chmod(0o600)
    real_uid = os.geteuid()
    monkeypatch.setattr(keys.os, "geteuid", lambda: real_uid + 1)
    store = EnvFileStore(path)
    assert store.available() is False
    with pytest.raises(KeyStoreError):
        store.get("KEY")


def test_env_file_atomic_write_failure_leaves_old_file(
    isolated: Isolation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolated.tmp_path / "env"
    path.write_text("KEY=existing-value-123\n")
    path.chmod(0o600)
    store = EnvFileStore(path)

    def fail_replace(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(keys.os, "replace", fail_replace)
    value = "new-secret-value-123"
    with pytest.raises(KeyStoreError) as excinfo:
        store.set("KEY", value)
    assert value not in str(excinfo.value)
    assert path.read_text() == "KEY=existing-value-123\n"
    assert not [item for item in isolated.tmp_path.iterdir() if item.name.startswith(".env-")]


def test_env_file_set_validates_input(isolated: Isolation) -> None:
    store = EnvFileStore(isolated.tmp_path / "env")
    with pytest.raises(KeyValidationError):
        store.set("bad-name", "value-12345")
    with pytest.raises(KeyValidationError):
        store.set("GOOD_NAME", "line1\nEVIL=value")
    assert not (isolated.tmp_path / "env").exists()


class MemoryStore:
    def __init__(
        self, name: str, values: dict[str, str] | None = None, *, available: bool = True,
    ) -> None:
        self.name = name
        self.values = dict(values or {})
        self.is_available = available
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, str]] = []
        self.clear_calls: list[str] = []

    def available(self) -> bool:
        return self.is_available

    def get(self, key: str) -> str | None:
        self.get_calls.append(key)
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        self.set_calls.append((key, value))
        self.values[key] = value

    def clear(self, key: str) -> None:
        self.clear_calls.append(key)
        self.values.pop(key, None)


def test_load_keys_first_hit_wins_in_store_order() -> None:
    keyring = MemoryStore("keyring", {"A_KEY": "keyring-a", "SHARED_KEY": "keyring-s"})
    env_file = MemoryStore(
        "env-file", {"SHARED_KEY": "env-s", "ENV_ONLY": "env-only-1"},
    )
    unavailable = MemoryStore("other", {"HIDDEN": "hidden"}, available=False)
    loaded = load_keys(
        ["A_KEY", "SHARED_KEY", "ENV_ONLY", "MISSING_KEY", "A_KEY"],
        [keyring, env_file, unavailable],
    )
    assert loaded == {
        "A_KEY": "keyring-a",
        "SHARED_KEY": "keyring-s",
        "ENV_ONLY": "env-only-1",
    }
    assert "HIDDEN" not in loaded
    assert keyring.get_calls == ["A_KEY", "SHARED_KEY", "ENV_ONLY", "MISSING_KEY"]
    assert env_file.get_calls == ["ENV_ONLY", "MISSING_KEY"]


def test_keyring_default_stores_path(isolated: Isolation) -> None:
    config_dir = isolated.tmp_path / "config"
    stores = default_stores(config_dir)
    assert [store.name for store in stores] == ["keyring", "env-file"]
    assert isinstance(stores[0], SecretToolStore)
    assert isinstance(stores[1], EnvFileStore)
    assert stores[1].path == config_dir / "env"
    ring = KeyRing.default_stores(config_dir)
    assert isinstance(ring, KeyRing)
    assert [store.name for store in ring.stores] == ["keyring", "env-file"]


def test_keyring_set_prefers_keyring_and_clear_clears_it(isolated: Isolation) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.bus_services(["org.freedesktop.secrets"])
    config_dir = isolated.tmp_path / "config"
    ring = KeyRing.default_stores(config_dir)
    value = "keyring-secret-123"
    assert ring.set_key("MY_KEY", value) == "keyring"
    assert not (config_dir / "env").exists()
    assert SecretToolStore().get("MY_KEY") == value
    assert ring.present("MY_KEY") == "keyring"
    assert ring.present("MISSING_KEY") is None
    assert load_keys(["MY_KEY"], default_stores(config_dir)) == {"MY_KEY": value}

    ring.clear_key("MY_KEY")
    assert SecretToolStore().get("MY_KEY") is None
    assert ring.present("MY_KEY") is None


def test_keyring_falls_back_to_env_file_and_clears_everywhere(
    isolated: Isolation,
) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.bus_services(["org.kde.secretservicecompat (activatable)"])
    config_dir = isolated.tmp_path / "config"
    ring = KeyRing.default_stores(config_dir)
    value = "env-secret-value-123"
    assert ring.set_key("MY_KEY", value) == "env-file"
    path = config_dir / "env"
    assert path.read_text() == f"MY_KEY={value}\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert isolated.calls() == []
    assert ring.present("MY_KEY") == "env-file"
    assert load_keys(["MY_KEY"], default_stores(config_dir)) == {"MY_KEY": value}

    # Also put a value in the keyring so clearing has to touch both stores.
    isolated.bus_services(["org.freedesktop.secrets"])
    SecretToolStore().set("MY_KEY", "keyring-secret-123")
    ring.clear_key("MY_KEY")
    assert "MY_KEY" not in path.read_text()
    assert SecretToolStore().get("MY_KEY") is None
    assert ring.present("MY_KEY") is None


def test_keyring_clear_continues_after_store_failure() -> None:
    class FailingStore(MemoryStore):
        def clear(self, key: str) -> None:
            raise KeyStoreError("boom")

    failing = FailingStore("keyring", available=True)
    env_file = MemoryStore("env-file", {"MY_KEY": "env-secret-value-123"})
    ring = KeyRing([failing, env_file])
    with pytest.raises(KeyStoreError):
        ring.clear_key("MY_KEY")
    assert env_file.clear_calls == ["MY_KEY"]
    assert "MY_KEY" not in env_file.values


def test_keyring_set_validation_and_no_store(isolated: Isolation) -> None:
    store = MemoryStore("env-file")
    ring = KeyRing([store])
    for name, value in (
        ("bad-name", "good-value-123"),
        ("GOOD_NAME", "short"),
        ("GOOD_NAME", "has space 123"),
        ("GOOD_NAME", "line\nvalue123"),
    ):
        with pytest.raises(KeyValidationError) as excinfo:
            ring.set_key(name, value)
        assert value not in str(excinfo.value)
    assert store.set_calls == []

    config_dir = isolated.tmp_path / "config"
    config_dir.mkdir()
    target = isolated.tmp_path / "target"
    target.write_text("")
    target.chmod(0o600)
    (config_dir / "env").symlink_to(target)
    with pytest.raises(KeyStoreError):
        KeyRing.default_stores(config_dir).set_key("GOOD_NAME", "good-value-123")


def test_keyring_canary_value_is_not_in_argv_env_or_files(
    isolated: Isolation,
) -> None:
    isolated.secret_tool()
    isolated.busctl()
    isolated.bus_services(["org.freedesktop.secrets"])
    config_dir = isolated.tmp_path / "config"
    ring = KeyRing.default_stores(config_dir)
    canary = "canary-key-value-7f3a9c"
    assert ring.set_key("CANARY_KEY", canary) == "keyring"
    recorded = (isolated.state_dir / "calls.jsonl").read_text()
    assert canary not in recorded
    for call in isolated.calls():
        assert canary not in json.dumps(call["argv"])
        assert canary not in json.dumps(call["env"])
    env_path = config_dir / "env"
    assert not env_path.exists()
    for path in isolated.tmp_path.rglob("*"):
        if path.is_file() and path != isolated.state_dir / "secrets.json":
            assert canary not in path.read_text(errors="replace"), path

    loaded = load_keys(["CANARY_KEY"], default_stores(config_dir))
    secrets = SecretStore()
    for name, value in loaded.items():
        secrets.put(name, value)
    assert canary not in secrets.redact(f"leaked {canary} here")
    assert canary not in repr(secrets)
    assert secrets.get("CANARY_KEY") == canary

    (isolated.state_dir / "fail_store").write_text("x")
    with pytest.raises(KeyStoreError) as excinfo:
        ring.set_key("CANARY_KEY", canary)
    assert canary not in str(excinfo.value)
