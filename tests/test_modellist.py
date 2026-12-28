from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import pytest

from factory_graph import config as config_module
from factory_graph import docstore, external, modellist
from factory_graph.config import ProviderConfig
from factory_graph.api import schema as api_schema
from factory_graph.api.client import RpcClient
from factory_graph.api.server import RpcError
from factory_graph.app import App
from factory_graph.contracts import Progress, Usage
from factory_graph.docstore import instructions
from factory_graph.harness.fallback import FallbackHarness
from factory_graph.contracts import (
    Capabilities, ModelRef, RoleRequest, RoleResult, Status,
    Access, Output,
)
from factory_graph.keys import EnvFileStore, KeyRing
from factory_graph.queue import TicketQueue
from factory_graph.runlog import Recorder
from factory_graph.secrets import SecretStore
from test_api_handlers import Api


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    instance = Api(tmp_path / "srv", monkeypatch).start()
    try:
        yield instance
    finally:
        instance.close()


class LocalServer:
    def __init__(self, responder: Callable[[BaseHTTPRequestHandler], None]) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responder = responder
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                headers = {key.lower(): value for key, value in self.headers.items()}
                outer.requests.append({"path": self.path, "headers": headers})
                try:
                    outer.responder(self)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "LocalServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


def _reply(status: int = 200, body: bytes = b"", headers: dict[str, str] | None = None):
    def respond(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(status)
        sent = {"Content-Type": "application/json"}
        sent.update(headers or {})
        if "Content-Length" not in sent:
            sent["Content-Length"] = str(len(body))
        for key, value in sent.items():
            handler.send_header(key, value)
        handler.end_headers()
        if body:
            handler.wfile.write(body)
        handler.close_connection = True
    return respond


def _json_reply(payload: Any, status: int = 200, headers: dict[str, str] | None = None):
    return _reply(status, json.dumps(payload).encode("utf-8"), headers)


def _configure(api: Api, provider_id: str, base_url: str, *, kind: str = "openai",
               key_env: str = "MODEL_KEY", key: str | None = "sk-test-1234567890") -> None:
    api.call(
        "provider.save", id=provider_id, kind=kind, base_url=base_url,
        api_key_env=key_env,
    )
    if key is not None:
        api.call("key.set", name=key_env, value=key)


def test_provider_models_request_shape_openai_and_anthropic(api: Api) -> None:
    with LocalServer(_json_reply({
        "object": "list",
        "data": [
            {"id": "model-one", "display_name": "Model One"},
            {"id": "model-two"},
        ],
    })) as server:
        _configure(api, "acme", f"{server.url}/v1", key="sk-acme-SECRET-1234")
        result = api.call("provider.models", id="acme")
        assert result["source"] == "live"
        assert result["problem"] is None
        assert result["truncated"] is False
        assert result["fetched_at"] is not None
        assert result["models"] == [
            {"id": "model-one", "detail": "Model One"},
            {"id": "model-two", "detail": None},
        ]
        kind, data = api.error("provider.models", id="missing")
        assert kind == "NOT_FOUND" and data["what"] == "provider"
        request = server.requests[0]
        assert request["path"] == "/v1/models"
        assert request["headers"]["authorization"] == "Bearer sk-acme-SECRET-1234"
        assert request["headers"]["accept-encoding"] == "identity"

    with LocalServer(_json_reply({
        "data": [
            {"id": "claude-a", "type": "model", "display_name": "Claude A"},
        ],
        "has_more": True,
    })) as server:
        _configure(
            api, "anth", server.url, kind="anthropic", key_env="ANTH_KEY",
            key="sk-anth-SECRET-1234",
        )
        result = api.call("provider.models", id="anth")
        assert result["source"] == "live"
        assert result["truncated"] is True
        assert result["models"] == [{"id": "claude-a", "detail": "Claude A"}]
        request = server.requests[0]
        parts = urlsplit(request["path"])
        assert parts.path == "/v1/models"
        assert parts.query == "limit=1000"
        assert request["headers"]["authorization"] == "Bearer sk-anth-SECRET-1234"
        assert request["headers"]["anthropic-version"] == "2026-10-21"
        assert request["headers"]["accept-encoding"] == "identity"


def test_anthropic_sdk_credentials_read_both_standard_keys(tmp_path: Path) -> None:
    with LocalServer(_json_reply({"data": [{"id": "claude-sdk"}]})) as server:
        provider = ProviderConfig(
            harness="native", kind="anthropic", base_url=server.url,
            credentials="sdk",
        )
        providers = {"anth": provider}
        store = EnvFileStore(tmp_path / "env")
        store.set("ANTHROPIC_AUTH_TOKEN", "token-fallback-1234")
        models = modellist.ModelList(
            lambda: providers, KeyRing([store]), tmp_path / "state",
        )
        first = models.get("anth")
        assert first["models"] == [{"id": "claude-sdk", "detail": None}]
        assert server.requests[0]["headers"]["authorization"] == "Bearer token-fallback-1234"
        store.set("ANTHROPIC_API_KEY", "api-key-first-1234")
        models.invalidate()
        models.get("anth")
        assert server.requests[1]["headers"]["authorization"] == "Bearer api-key-first-1234"


def test_unsupported_harness_is_not_offered_without_any_request(tmp_path: Path) -> None:
    providers = {"custom": ProviderConfig(harness="other", kind="openai")}
    models = modellist.ModelList(lambda: providers, None, tmp_path / "state")
    result = models.get("custom")
    assert result["source"] == "none"
    assert result["problem"] == "not_offered"
    assert result["models"] == []


def test_redirect_is_refused_and_never_reaches_second_server(api: Api) -> None:
    with LocalServer(_json_reply({"data": []})) as second:
        with LocalServer(_reply(302, b"", {"Location": f"{second.url}/models"})) as first:
            _configure(api, "redir", f"{first.url}/v1")
            result = api.call("provider.models", id="redir")
            assert result["source"] == "none"
            assert result["problem"] == "bad_reply"
            assert result["models"] == []
            assert len(first.requests) == 1
            assert second.requests == []


def test_hostile_http_replies_are_classified_and_never_leak_the_key(
    api: Api, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key = "sk-CANARY-9f8e7d6c5b4a"
    key_env = "CANARY_MODEL_KEY"

    def run_case(responder, *, timeout: float | None = None) -> tuple[dict[str, Any], list[Any]]:
        with LocalServer(responder) as server:
            _configure(api, "target", f"{server.url}/v1", key_env=key_env, key=key)
            old_total = modellist.TOTAL_S
            if timeout is not None:
                modellist.TOTAL_S = timeout
            try:
                result = api.call("provider.models", id="target", refresh=True)
            finally:
                modellist.TOTAL_S = old_total
            return result, server.requests

    result, _ = run_case(_reply(401, f"unauthorized key {key}".encode(), {"Content-Type": "text/html"}))
    assert result["problem"] == "refused"

    result, _ = run_case(_reply(200, b"<html><body>not json</body></html>"))
    assert result["problem"] == "bad_reply"

    deep = b"[" * 5000 + b"]" * 5000
    result, _ = run_case(_reply(200, deep))
    assert result["problem"] == "bad_reply"

    huge = b"a" * (9 * 1024 * 1024)
    result, _ = run_case(_reply(200, huge))
    assert result["problem"] == "bad_reply"

    bomb = b"\x1f\x8b" + b"\0" * 2048
    result, _ = run_case(_reply(200, bomb, {"Content-Encoding": "gzip"}))
    assert result["problem"] == "bad_reply"

    def slow(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "10")
        handler.end_headers()
        for _ in range(10):
            handler.wfile.write(b"x")
            handler.wfile.flush()
            time.sleep(0.2)
        handler.close_connection = True

    started = time.monotonic()
    result, _ = run_case(slow, timeout=0.5)
    assert result["problem"] == "timeout"
    assert time.monotonic() - started < 2.0

    release = threading.Event()

    def silent(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "1")
        handler.end_headers()
        release.wait(5)

    try:
        result, _ = run_case(silent, timeout=0.4)
        assert result["problem"] == "timeout"
    finally:
        release.set()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    closed_env = "CLOSED_MODEL_KEY"
    api.call(
        "provider.save", id="closed", kind="openai",
        base_url=f"http://127.0.0.1:{port}/v1", api_key_env=closed_env,
    )
    api.call("key.set", name=closed_env, value=key)
    result = api.call("provider.models", id="closed")
    assert result["problem"] == "unreachable"

    for status, problem in (
        (403, "refused"), (404, "not_offered"), (405, "not_offered"),
        (429, "unreachable"), (500, "unreachable"),
    ):
        with LocalServer(_reply(status, b"error")) as server:
            _configure(
                api, "statuscheck", f"{server.url}/v1",
                key_env="STATUS_KEY", key=key,
            )
            result = api.call("provider.models", id="statuscheck", refresh=True)
            assert result["problem"] == problem, status

    raw = json.dumps(result)
    assert key not in raw
    assert key not in caplog.text
    for path in (
        api.queue.db_path,
        Path(f"{api.queue.db_path}-wal"),
        Path(f"{api.queue.db_path}-shm"),
    ):
        if path.exists():
            assert key.encode("utf-8") not in path.read_bytes()


def test_bad_ids_duplicates_key_models_and_non_text_types_are_left_out(api: Api) -> None:
    key = "sk-FILTER-SECRET-99887766"
    key_env = "FILTER_KEY"
    data = [
        {"id": "good-1", "display_name": "Good One"},
        {"id": "good-1", "display_name": "Duplicate"},
        {"id": "bad id"},
        {"id": "bad\u200b"},
        {"id": "x" * 201},
        {"id": f"has-{key}-inside"},
        {"id": "detail-leak", "display_name": f"secret {key} here"},
        {"id": "type-chat", "type": "chat"},
        {"id": "type-unknown", "type": "something-else"},
        {"id": "no-type"},
        {"id": "type-embedding", "type": "embedding"},
        {"id": "type-image", "type": "image"},
        {"id": "type-video", "type": "video"},
        {"id": "type-transcription", "type": "transcription"},
        {"id": "type-speech", "type": "speech"},
        {"id": "type-decision", "type": "decision"},
        {"id": "long-detail", "display_name": "d" * 121},
        {"id": "hidden-detail", "display_name": "bad\u200b"},
    ]
    with LocalServer(_json_reply({"data": data})) as server:
        _configure(api, "filter", f"{server.url}/v1", key_env=key_env, key=key)
        result = api.call("provider.models", id="filter")
        assert [item["id"] for item in result["models"]] == [
            "good-1", "type-chat", "type-unknown", "no-type",
            "long-detail", "hidden-detail",
        ]
        by_id = {item["id"]: item["detail"] for item in result["models"]}
        assert by_id["good-1"] == "Good One"
        assert by_id["long-detail"] is None
        assert by_id["hidden-detail"] is None
        assert key not in json.dumps(result)

    with LocalServer(_json_reply({
        "data": [{"id": f"m-{index}"} for index in range(9000)],
    })) as server:
        _configure(api, "many", f"{server.url}/v1", key_env="MANY_KEY", key=key)
        result = api.call("provider.models", id="many")
        assert len(result["models"]) == 2000
        assert result["truncated"] is True
        assert result["models"][0]["id"] == "m-0"
        assert result["models"][-1]["id"] == "m-1999"


def test_no_key_unsafe_address_and_opening_screens_send_nothing(api: Api, tmp_path: Path) -> None:
    with LocalServer(_json_reply({"data": [{"id": "m"}]})) as server:
        _configure(api, "nokey", f"{server.url}/v1", key_env="NO_KEY_ENV", key=None)
        result = api.call("provider.models", id="nokey")
        assert result["source"] == "none"
        assert result["problem"] == "no_key"
        assert result["models"] == []
        assert server.requests == []

    # Opening screens only reads existing data; no provider is contacted.
    with LocalServer(_json_reply({"data": [{"id": "m"}]})) as server:
        _configure(api, "screen", f"{server.url}/v1", key_env="SCREEN_KEY")
        api.call("provider.list")
        api.call("agent.list")
        api.call("agent.get", id="product")
        api.call("pipeline.list")
        api.call("pipeline.get", id="classic")
        api.call("settings.get")
        assert server.requests == []

    config_toml = (
        '[providers.remote]\n'
        'kind = "openai"\n'
        'base_url = "http://192.0.2.1/v1"\n'
        'api_key_env = "REMOTE_MODEL_KEY"\n'
    )
    api2 = Api(tmp_path / "srv2", pytest.MonkeyPatch(), config_toml=config_toml)
    # Config load only; no service needed for this check.
    cfg = config_module.load(
        None,
        {
            "HOME": str(api2.home), "XDG_CONFIG_HOME": str(api2.config_root),
            "XDG_STATE_HOME": str(api2.state_xdg), "XDG_RUNTIME_DIR": str(api2.runtime),
        },
    )
    assert cfg.providers["remote"].base_url == "http://192.0.2.1/v1"


def test_unsafe_address_problem(api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "unsafe"
    home, config_root = base / "home", base / "config"
    state, runtime = base / "state", base / "runtime"
    for path in (home, config_root, state, runtime):
        path.mkdir(parents=True, exist_ok=True)
    config_dir = config_root / "factory-graph"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(
        '[providers.remote]\nkind = "openai"\n'
        'base_url = "http://192.0.2.1/v1"\napi_key_env = "REMOTE_KEY"\n',
        encoding="utf-8",
    )
    contacted: list[Any] = []

    def forbidden_client(*args: Any, **kwargs: Any) -> Any:
        contacted.append((args, kwargs))
        raise AssertionError("an unsafe address must not create an HTTP client")

    monkeypatch.setattr(modellist.httpx2, "Client", forbidden_client)
    env = {
        "HOME": str(home), "XDG_CONFIG_HOME": str(config_root),
        "XDG_STATE_HOME": str(state), "XDG_RUNTIME_DIR": str(runtime),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    cfg = config_module.load(None, env)
    queue = TicketQueue(state)
    from factory_graph.core import Core
    core = Core(queue, cfg, config_path=None, state_dir=state, env=env)
    core.keys = KeyRing([EnvFileStore(core.config_dir / "env")])
    ctx = api_schema  # unused
    from factory_graph.api import h_providers, schema as s, server
    request_ctx = server.RequestContext(server=None, connection=None, context=core)  # type: ignore[arg-type]
    h_providers.key_set(request_ctx, s.KeySetParams.model_validate({
        "name": "REMOTE_KEY", "value": "sk-remote-12345678",
    }))
    result = asyncio.run(h_providers.provider_models(
        request_ctx, s.ProviderModelsParams.model_validate({"id": "remote"}),
    ))
    assert result["source"] == "none"
    assert result["problem"] == "address"
    assert result["models"] == []
    assert contacted == []


def test_failed_refresh_returns_the_earlier_list_and_is_not_cached(api: Api) -> None:
    fail = [False]

    def responder(handler: BaseHTTPRequestHandler) -> None:
        if fail[0]:
            _reply(500, b"error")(handler)
        else:
            _json_reply({"data": [{"id": "kept", "display_name": "Kept"}]})(handler)

    with LocalServer(responder) as server:
        _configure(api, "stale", f"{server.url}/v1", key_env="STALE_KEY")
        first = api.call("provider.models", id="stale")
        assert first["models"] == [{"id": "kept", "detail": "Kept"}]
        assert first["source"] == "live" and first["problem"] is None
        fail[0] = True
        second = api.call("provider.models", id="stale", refresh=True)
        assert second["models"] == first["models"]
        assert second["source"] == "live"
        assert second["fetched_at"] == first["fetched_at"]
        assert second["problem"] == "unreachable"
        # The failure did not replace the cached entry: a normal call still uses it.
        fail[0] = False
        third = api.call("provider.models", id="stale")
        assert third == first
        assert len(server.requests) == 2


def test_cache_cleared_by_key_clear_and_provider_remove(api: Api) -> None:
    with LocalServer(_json_reply({"data": [{"id": "inv"}]})) as server:
        _configure(api, "inv", f"{server.url}/v1", key_env="INV_KEY")
        api.call("provider.models", id="inv")
        before = api.core.models.generation
        api.call("key.clear", name="INV_KEY")
        assert api.core.models.generation == before + 1
        missing = api.call("provider.models", id="inv")
        assert missing["problem"] == "no_key"
        assert len(server.requests) == 1
        api.call("key.set", name="INV_KEY", value="sk-inv-12345678")
        api.call("provider.models", id="inv")
        assert len(server.requests) == 2
        before = api.core.models.generation
        api.call("provider.remove", id="inv")
        assert api.core.models.generation == before + 1
        kind, data = api.error("provider.models", id="inv")
        assert kind == "NOT_FOUND" and data["what"] == "provider"
        assert len(server.requests) == 2


def test_cache_concurrency_and_invalidation(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalServer(_json_reply({"data": [{"id": "m1"}]})) as server:
        _configure(api, "cache", f"{server.url}/v1", key_env="CACHE_KEY")
        first = api.call("provider.models", id="cache")
        second = api.call("provider.models", id="cache")
        assert first == second
        assert len(server.requests) == 1
        refreshed = api.call("provider.models", id="cache", refresh=True)
        assert refreshed["models"][0]["id"] == "m1"
        assert len(server.requests) == 2
        # provider.save and key.set clear the cache.
        api.call(
            "provider.save", id="cache", kind="openai", base_url=f"{server.url}/v1",
            api_key_env="CACHE_KEY",
        )
        api.call("provider.models", id="cache")
        assert len(server.requests) == 3
        api.call("key.set", name="CACHE_KEY", value="sk-cache-NEW-12345678")
        api.call("provider.models", id="cache")
        assert len(server.requests) == 4

    # Cache expiry.
    clock = [100.0]
    with LocalServer(_json_reply({"data": [{"id": "age"}]})) as server:
        _configure(api, "age", f"{server.url}/v1", key_env="AGE_KEY")
        api.core.models._clock = lambda: clock[0]  # type: ignore[attr-defined]
        api.call("provider.models", id="age")
        assert len(server.requests) == 1
        clock[0] += modellist.CACHE_S + 1
        api.call("provider.models", id="age")
        assert len(server.requests) == 2

    # Two calls at once wait for one request.
    started, release = threading.Event(), threading.Event()

    def slow(handler: BaseHTTPRequestHandler) -> None:
        started.set()
        release.wait(5)
        _json_reply({"data": [{"id": "shared"}]})(handler)

    with LocalServer(slow) as server:
        _configure(api, "shared", f"{server.url}/v1", key_env="SHARED_KEY")
        results: list[Any] = [None, None]

        def call(index: int) -> None:
            client = RpcClient(api.socket_path, timeout=20).connect()
            try:
                results[index] = client.call("provider.models", {"id": "shared"})
            finally:
                client.close()

        first_thread = threading.Thread(target=call, args=(0,))
        first_thread.start()
        assert started.wait(5)
        second_thread = threading.Thread(target=call, args=(1,))
        second_thread.start()
        time.sleep(0.1)
        release.set()
        first_thread.join(10)
        second_thread.join(10)
        assert results[0] == results[1]
        assert results[0]["models"] == [{"id": "shared", "detail": None}]
        assert len(server.requests) == 1

    # A reply started before key.set is returned but not stored.
    old_key = "sk-old-key-11111111"
    new_key = "sk-new-key-22222222"
    started, release = threading.Event(), threading.Event()

    def keyed(handler: BaseHTTPRequestHandler) -> None:
        auth = handler.headers.get("Authorization", "")
        if auth.endswith(old_key):
            started.set()
            release.wait(5)
            model = "old-model"
        else:
            model = "new-model"
        _json_reply({"data": [{"id": model}]})(handler)

    with LocalServer(keyed) as server:
        _configure(api, "keyed", f"{server.url}/v1", key_env="KEYED_KEY", key=old_key)
        result_box: list[Any] = []

        def call_old() -> None:
            client = RpcClient(api.socket_path, timeout=20).connect()
            try:
                result_box.append(client.call("provider.models", {"id": "keyed"}))
            finally:
                client.close()

        thread = threading.Thread(target=call_old)
        thread.start()
        assert started.wait(5)
        api.call("key.set", name="KEYED_KEY", value=new_key)
        release.set()
        thread.join(10)
        assert result_box[0]["models"] == [{"id": "old-model", "detail": None}]
        assert len(server.requests) == 1
        fresh = api.call("provider.models", id="keyed")
        assert fresh["models"] == [{"id": "new-model", "detail": None}]
        assert len(server.requests) == 2
        assert server.requests[1]["headers"]["authorization"] == f"Bearer {new_key}"
        again = api.call("provider.models", id="keyed")
        assert again["models"] == [{"id": "new-model", "detail": None}]
        assert len(server.requests) == 2


def _fake_claude(tmp_path: Path) -> tuple[Path, Path, Path]:
    folder = tmp_path / "fake-claude"
    folder.mkdir()
    script = folder / "claude"
    mode = folder / "mode"
    log = folder / "log.jsonl"
    mode.write_text("good", encoding="utf-8")
    payload = json.dumps({
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": "1",
            "response": {
                "models": [
                    {"value": "default", "resolvedModel": "claude-opus-5-6"},
                    {"value": "opus", "resolvedModel": "claude-opus-5-6"},
                    {"value": "sonnet", "resolvedModel": "claude-sonnet-5-6"},
                    {"value": "opus", "resolvedModel": "claude-opus-5-6"},
                    {"value": "mystery", "resolvedModel": "claude-mystery-1"},
                ],
            },
        },
    })
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"log = {str(log)!r}\n"
        f"mode = open({str(mode)!r}, encoding='utf-8').read().strip()\n"
        "stdin = sys.stdin.read()\n"
        "with open(log, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv, 'stdin': stdin}) + '\\n')\n"
        "if mode == 'hang':\n"
        "    time.sleep(5)\n"
        "if mode == 'exit1':\n"
        "    sys.exit(1)\n"
        "if mode == 'garbage':\n"
        "    print('not json')\n"
        "    sys.exit(0)\n"
        f"print({payload!r})\n",
    )
    script.chmod(0o755)
    return script, mode, log


def test_claude_code_live_list_and_fixed_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, mode, log = _fake_claude(tmp_path)
    config_toml = (
        "[providers.claude-code]\nharness = \"claude-code\"\n"
        f"binary = {json.dumps(str(script))}\n"
    )
    api = Api(tmp_path / "srv", monkeypatch, config_toml=config_toml).start()
    try:
        result = api.call("provider.models", id="claude-code")
        assert result["source"] == "live"
        assert result["problem"] is None
        assert [item["id"] for item in result["models"]] == [
            "opus", "sonnet", "mystery",
            "claude-opus-5-6", "claude-sonnet-5-6", "claude-mystery-1",
        ]
        assert result["models"][0]["detail"] == "claude-opus-5-6"
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        assert len(lines) == 1
        argv = lines[0]["argv"]
        for flag in ("-p", "--input-format", "stream-json", "--output-format",
                     "stream-json", "--verbose", "--restricted",
                     "--strict-mcp-config", "--tools", "--no-session-persistence",
                     "--disable-slash-commands", "--no-chrome"):
            assert flag in argv
        assert argv[argv.index("--tools") + 1] == ""
        assert json.loads(lines[0]["stdin"].strip()) == {
            "type": "control_request", "request_id": "1",
            "request": {"subtype": "initialize"},
        }
        # The live list is cached: changing the fake does not fetch again without refresh.
        mode.write_text("garbage", encoding="utf-8")
        cached = api.call("provider.models", id="claude-code")
        assert cached["source"] == "live"
        assert len(log.read_text().splitlines()) == 1

        fixed_ids = list(modellist.FIXED_CLAUDE_MODELS)
        api.core.models.invalidate()
        garbage = api.call("provider.models", id="claude-code")
        assert garbage["source"] == "fixed"
        assert garbage["fetched_at"] is None
        assert [item["id"] for item in garbage["models"]] == fixed_ids
        assert garbage["problem"] == "bad_reply"

        api.core.models.invalidate()
        mode.write_text("exit1", encoding="utf-8")
        failed = api.call("provider.models", id="claude-code")
        assert failed["source"] == "fixed"
        assert failed["problem"] == "bad_reply"
        assert [item["id"] for item in failed["models"]] == fixed_ids

        api.core.models.invalidate()
        mode.write_text("hang", encoding="utf-8")
        old_timeout = modellist.CLI_TIMEOUT_S
        modellist.CLI_TIMEOUT_S = 0.3
        try:
            timed = api.call("provider.models", id="claude-code")
        finally:
            modellist.CLI_TIMEOUT_S = old_timeout
        assert timed["source"] == "fixed"
        assert timed["problem"] == "timeout"
        assert [item["id"] for item in timed["models"]] == fixed_ids
    finally:
        api.close()

    missing_config = (
        "[providers.claude-code]\nharness = \"claude-code\"\n"
        'binary = "/nonexistent/claude-for-test"\n'
    )
    api2 = Api(tmp_path / "srv2", monkeypatch, config_toml=missing_config).start()
    try:
        missing = api2.call("provider.models", id="claude-code")
        assert missing["source"] == "fixed"
        assert missing["problem"] == "unreachable"
        assert [item["id"] for item in missing["models"]] == list(modellist.FIXED_CLAUDE_MODELS)
    finally:
        api2.close()


def test_schema_live_agent_pipeline_hash_and_agent_instructions(api: Api) -> None:
    docs = api.core.docs
    old_skill = (
        "---\nname: Old skill\ndescription: A skill\n---\n\nOLD SKILL TEXT\n"
    )
    new_skill = (
        "---\nname: New skill\ndescription: A skill\n---\n\nNEW SKILL TEXT\n"
    )
    docs.skills.save("old-skill", old_skill)
    docs.skills.save("new-skill", new_skill)
    base = docs.get_agent("build")[0]
    frozen_doc = base.model_copy(update={
        "id": "builder", "name": "Builder", "role": "build",
        "prompt": "FROZEN PROMPT", "models": ["claude-code/opus"],
        "escalation": ["claude-code/opus"], "escalate_after": 4,
        "effort": "medium", "access": "read", "skills": ["old-skill"],
        "timeout_s": 60, "max_turns": 10,
    })
    docs.save_agent(frozen_doc)
    current_doc = frozen_doc.model_copy(update={
        "prompt": "LIVE PROMPT",
        "models": ["opencode-go/glm-5.3"],
        "escalation": ["opencode-go/step-5"],
        "escalate_after": 2,
        "effort": "low",
        "access": "write",
        "skills": ["new-skill"],
        "timeout_s": 120,
        "max_turns": 20,
    })
    saved_hash = docs.save_agent(current_doc, base_hash=docs.get_agent("builder")[1])[0]

    classic = docs.get_pipeline("classic")[0].model_dump(mode="json")
    digest = "a" * 64
    api.queue.put_document(digest, {
        "pipeline": classic,
        "agents": {"builder": frozen_doc.model_dump(mode="json")},
        "skills": {"old-skill": old_skill},
    })
    got = api.call("pipeline.get", hash=digest)
    agent = got["agents"]["builder"]
    assert agent["models"] == ["opencode-go/glm-5.3"]
    assert agent["escalation"] == ["opencode-go/step-5"]
    assert agent["escalate_after"] == 2
    assert agent["effort"] == "low"
    assert agent["timeout_s"] == 120
    assert agent["max_turns"] == 20
    assert agent["prompt"] == "FROZEN PROMPT"
    assert agent["access"] == "read"
    assert agent["skills"] == ["old-skill"]

    current_text = api.call("agent.instructions", id="builder")["text"]
    assert current_text == instructions(current_doc, docs.skills.texts())
    assert "LIVE PROMPT" in current_text and "NEW SKILL TEXT" in current_text
    assert "FROZEN PROMPT" not in current_text
    frozen_text = api.call(
        "agent.instructions", id="builder", pipeline_hash=digest,
    )["text"]
    assert frozen_text == instructions(frozen_doc, {"old-skill": old_skill})
    assert "FROZEN PROMPT" in frozen_text and "OLD SKILL TEXT" in frozen_text
    assert "LIVE PROMPT" not in frozen_text and "NEW SKILL TEXT" not in frozen_text
    assert saved_hash

    with pytest.raises(RpcError) as caught:
        api.call("agent.instructions", id="missing-agent")
    assert caught.value.kind == "NOT_FOUND"
    with pytest.raises(RpcError) as caught:
        api.call("agent.instructions", id="builder", pipeline_hash="f" * 64)
    assert caught.value.kind == "NOT_FOUND"
    with pytest.raises(RpcError) as caught:
        api.call("agent.instructions", id="not-in-bundle", pipeline_hash=digest)
    assert caught.value.kind == "NOT_FOUND"


class StubHarness:
    name = "stub"

    def __init__(self, results: list[RoleResult]) -> None:
        self.results = list(results)
        self.requests: list[RoleRequest] = []

    def capabilities(self) -> Capabilities:
        return Capabilities(enforces_access=True, sandboxed=True, resume=True, usage=True)

    def run(self, request: RoleRequest) -> RoleResult:
        self.requests.append(request)
        return self.results.pop(0)


def _request(session: str = "s1") -> RoleRequest:
    return RoleRequest(
        ticket_id="t-1", role="build", instructions="SYS", task="TASK",
        cwd=Path("."), access=Access.WRITE, output=Output.REPORT,
        session_id=session, model=ModelRef("p", "m"),
    )


def test_fallback_emits_model_progress_on_choice_fallback_and_resume(tmp_path: Path) -> None:
    p1, p2 = ModelRef("p1", "first"), ModelRef("p2", "second")
    events: list[Progress] = []
    h1 = StubHarness([RoleResult(Status.LIMIT, error="down")])
    h2 = StubHarness([RoleResult(Status.OK, text="ok", model="second")])
    fallback = FallbackHarness(
        [(p1, h1), (p2, h2)], 2, 600,
        records_dir=tmp_path / "handovers",
        clock=lambda: 0.0, progress=events.append,
    )
    result = fallback.run(_request())
    assert result.status == Status.OK
    assert [(e.kind, dict(e.data)) for e in events] == [
        ("model", {"model": "first"}), ("model", {"model": "second"}),
    ]
    assert events[0].session_id == "s1" and events[1].session_id == "s1.h1"

    # Resume: the existing record starts at the fallback model.
    events2: list[Progress] = []
    r1 = StubHarness([])
    r2 = StubHarness([RoleResult(Status.OK, text="resumed", model="second")])
    fallback2 = FallbackHarness(
        [(p1, r1), (p2, r2)], 2, 600,
        records_dir=tmp_path / "handovers",
        clock=lambda: 1000.0, progress=events2.append,
    )
    resumed = fallback2.run(_request())
    assert resumed.status == Status.OK
    assert r1.requests == [] and len(r2.requests) == 1
    assert [(e.kind, dict(e.data)) for e in events2] == [("model", {"model": "second"})]


def test_runlog_model_progress_updates_running_run_and_not_finished(tmp_path: Path) -> None:
    queue = TicketQueue(tmp_path / "state")
    ticket = queue.add("Run model")
    rec = Recorder(queue.db_path, SecretStore())
    try:
        run_id = rec.run_started(
            key="k1", ticket_id=ticket.id, generation=0, node="build",
            agent="builder", role="build", round=1, tree=None,
        )
        rec.progress(Progress("k1", "model", {"model": "p/first"}))
        rows = _rows(queue.db_path, "SELECT * FROM runs WHERE id = ?", (run_id,))
        assert rows[0]["model"] == "p/first"
        rec.progress(Progress("k1", "model", {"model": "p/second"}))
        rows = _rows(queue.db_path, "SELECT * FROM runs WHERE id = ?", (run_id,))
        assert rows[0]["model"] == "p/second"
        rec.run_finished("k1", state="ok", model="p/final", output={"summary": "x"})
        rec.progress(Progress("k1", "model", {"model": "p/late"}))
        rows = _rows(queue.db_path, "SELECT * FROM runs WHERE id = ?", (run_id,))
        assert rows[0]["model"] == "p/final"
        rec.flush()
        events = _rows(
            queue.db_path,
            "SELECT kind, data FROM events WHERE run_id = ? ORDER BY seq", (run_id,),
        )
        model_events = [json.loads(row["data"]) for row in events if row["kind"] == "run_model"]
        assert model_events == [{"model": "p/first"}, {"model": "p/second"}]
    finally:
        rec.close()


def _rows(path: Path, sql: str, params: tuple[Any, ...] = ()):
    import sqlite3
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def test_app_emits_model_for_primary_and_escalated_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "app"
    home, config_root, state_xdg, runtime = (
        base / "home", base / "config", base / "state-xdg", base / "runtime",
    )
    for path in (home, config_root, state_xdg, runtime):
        path.mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(home), "XDG_CONFIG_HOME": str(config_root),
        "XDG_STATE_HOME": str(state_xdg), "XDG_RUNTIME_DIR": str(runtime),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = config_module.load(None, env)
    state = base / "state"
    queue = TicketQueue(state)
    ticket = queue.add("Model events")
    harness = StubHarness([
        RoleResult(Status.OK, text="primary", model="m"),
        RoleResult(Status.OK, text="escalated", model="m"),
    ])
    app = App(config, state, harness=harness, queue=queue, env=env)
    try:
        recorder = app.recorder
        request = _request("sess-primary")
        assert recorder.run_started(
            key="sess-primary", ticket_id=ticket.id, generation=0, node="build",
            agent="build", role="build", round=0, tree=None,
        )
        app.role_harnesses["build"].run(request)
        primary = config.roles["build"].models[0].model
        assert _rows(
            queue.db_path, "SELECT model FROM runs WHERE key = ?", ("sess-primary",),
        )[0]["model"] == primary

        assert recorder.run_started(
            key="sess-escalated", ticket_id=ticket.id, generation=0, node="build",
            agent="build", role="build", round=1, tree=None,
        )
        app.escalated_harnesses["build"].run(_request("sess-escalated"))
        escalated = config.roles["build"].escalation[0].model
        assert _rows(
            queue.db_path, "SELECT model FROM runs WHERE key = ?", ("sess-escalated",),
        )[0]["model"] == escalated
        recorder.flush()
        rows = _rows(
            queue.db_path,
            "SELECT run_id, data FROM events WHERE kind = 'run_model' ORDER BY seq",
        )
        models = [json.loads(row["data"])["model"] for row in rows]
        assert models == [primary, escalated]
    finally:
        app.close()


def test_keyring_get_reads_the_stored_value(tmp_path: Path) -> None:
    store = EnvFileStore(tmp_path / "env")
    ring = KeyRing([store])
    store.set("MY_MODEL_KEY", "secret-value-1234")
    assert ring.get("MY_MODEL_KEY") == "secret-value-1234"
    assert ring.get("MISSING_KEY") is None
