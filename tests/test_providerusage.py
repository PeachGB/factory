from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from factory_graph import providerusage
from factory_graph.api import schema as api_schema
from factory_graph.api.client import RpcClient
from factory_graph.providerusage import UsageList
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


def _go_payload() -> dict[str, Any]:
    return {
        "usage": {
            "rolling": {
                "status": "ok", "percent": 42,
                "resetsAt": "2026-12-28T18:00:00Z",
            },
            "weekly": {
                "status": "rate-limited", "percent": 100,
                "resetsAt": "2027-01-04T00:00:00+00:00",
            },
            "monthly": {
                "status": "ok", "percent": 0, "resetsAt": None,
            },
        },
        "account": {"email": "ACCOUNT_CANARY@example.invalid"},
        "session": {"token": "SESSION_CANARY"},
    }


def _go_api(api: Api, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", url)
    api.call("key.set", name="OPENCODE_API_KEY", value="sk-go-CANARY-1234567890")


def test_go_good_answer_shape_and_schema(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalServer(_json_reply(_go_payload())) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        result = api.call("provider.usage", id="opencode-go")
        assert set(result) == {"meters", "fetched_at", "problem"}
        assert result["problem"] is None
        assert result["fetched_at"] is not None
        assert result["meters"] == [
            {
                "name": "session", "percent": 42.0,
                "resets_at": "2026-12-28T18:00:00.000000+00:00", "limited": False,
            },
            {
                "name": "weekly", "percent": 100.0,
                "resets_at": "2027-01-04T00:00:00.000000+00:00", "limited": True,
            },
            {
                "name": "monthly", "percent": 0.0,
                "resets_at": None, "limited": False,
            },
        ]
        api_schema.ProviderUsageResult.model_validate(result)
        request = server.requests[0]
        assert request["path"] == "/usage"
        assert request["headers"]["authorization"] == "Bearer sk-go-CANARY-1234567890"
        assert request["headers"]["accept-encoding"] == "identity"
        assert "anthropic-version" not in request["headers"]
        raw = json.dumps(result)
        assert "ACCOUNT_CANARY" not in raw
        assert "SESSION_CANARY" not in raw
        kind, data = api.error("provider.usage", id="missing")
        assert kind == "NOT_FOUND" and data["what"] == "provider"


def test_go_not_offered_without_request(
    api: Api, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    with LocalServer(_json_reply(_go_payload())) as server:
        monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{server.url}/usage")
        for index, base_url in enumerate((
            "https://opencode.ai.evil.example/inference/go/v1",
            "https://opencode.ai/other/v1",
            "https://not-opencode.ai/inference/go/v1",
            "https://opencode.ai/inference/go-evil/v1",
            "https://opencode.ai:8443/inference/go/v1",
        )):
            provider_id = f"other-{index}"
            api.call(
                "provider.save", id=provider_id, kind="openai",
                base_url=base_url, api_key_env=f"OTHER_KEY_{index}",
            )
            result = api.call("provider.usage", id=provider_id)
            assert result == {
                "meters": [], "fetched_at": None, "problem": "not_offered",
            }
        assert server.requests == []

    cfg = (
        "[providers.custom]\nkind = \"openai\"\n"
        'base_url = "https://example.com/v1"\n'
        'api_key_env = "CUSTOM_KEY"\n'
        "[providers.httpgo]\nkind = \"openai\"\n"
        'base_url = "http://opencode.ai/inference/go/v1"\n'
        'api_key_env = "HTTPGO_KEY"\n'
        "[providers.userinfogo]\nkind = \"openai\"\n"
        'base_url = "https://evil@opencode.ai/inference/go/v1"\n'
        'api_key_env = "USERINFO_KEY"\n'
    )
    api2 = Api(tmp_path / "custom", monkeypatch, config_toml=cfg).start()
    try:
        for provider_id in ("custom", "httpgo", "userinfogo"):
            result = api2.call("provider.usage", id=provider_id)
            assert result == {
                "meters": [], "fetched_at": None, "problem": "not_offered",
            }, provider_id
    finally:
        api2.close()

    from factory_graph.config import ProviderConfig

    providers = {"odd": ProviderConfig(harness="other", kind="openai")}
    direct = UsageList(lambda: providers, None, tmp_path / "direct")
    assert direct.get("odd") == {
        "meters": [], "fetched_at": None, "problem": "not_offered",
    }


def test_go_no_key_and_problems(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalServer(_json_reply(_go_payload())) as server:
        monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{server.url}/usage")
        no_key = api.call("provider.usage", id="opencode-go")
        assert no_key == {"meters": [], "fetched_at": None, "problem": "no_key"}
        assert server.requests == []

    with LocalServer(_json_reply(_go_payload())) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        for status, problem in (
            (401, "refused"), (403, "refused"), (404, "not_offered"),
            (405, "not_offered"), (429, "unreachable"), (500, "unreachable"),
        ):
            with LocalServer(_reply(status, b"error body")) as tiny:
                monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{tiny.url}/usage")
                result = api.call("provider.usage", id="opencode-go", refresh=True)
                assert result["problem"] == problem, status
                assert result["meters"] == []
                assert result["fetched_at"] is None

    with LocalServer(_json_reply(_go_payload())) as second:
        with LocalServer(_reply(302, b"", {"Location": f"{second.url}/usage"})) as first:
            _go_api(api, monkeypatch, f"{first.url}/usage")
            result = api.call("provider.usage", id="opencode-go", refresh=True)
            assert result["problem"] == "bad_reply"
            assert len(first.requests) == 1
            assert second.requests == []

    for body in (
        b"<html>not json</html>",
        b"[" * 5000 + b"]" * 5000,
        b"a" * (providerusage.MAX_BYTES + 1024),
    ):
        with LocalServer(_reply(200, body)) as server:
            _go_api(api, monkeypatch, f"{server.url}/usage")
            result = api.call("provider.usage", id="opencode-go", refresh=True)
            assert result["problem"] == "bad_reply"

    with LocalServer(_reply(200, b"\x1f\x8b" + b"\0" * 2048, {"Content-Encoding": "gzip"})) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        assert api.call("provider.usage", id="opencode-go", refresh=True)["problem"] == "bad_reply"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"http://127.0.0.1:{port}/usage")
    api.core.usage.invalidate()
    assert api.call("provider.usage", id="opencode-go")["problem"] == "unreachable"

    def silent(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "1")
        handler.end_headers()
        time.sleep(1.5)
        handler.close_connection = True

    with LocalServer(silent) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        old_total = providerusage.TOTAL_S
        providerusage.TOTAL_S = 0.2
        try:
            started = time.monotonic()
            result = api.call("provider.usage", id="opencode-go", refresh=True)
            assert result["problem"] == "timeout"
            assert time.monotonic() - started < 1.0
        finally:
            providerusage.TOTAL_S = old_total

    # Invalid JSON is refused before any shape handling.
    with LocalServer(_reply(200, b"not json")) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        assert api.call("provider.usage", id="opencode-go", refresh=True)["problem"] == "bad_reply"


def test_go_hostile_values_and_account_data_never_leak(
    api: Api, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key = "sk-GO-HOSTILE-9f8e7d6c5b4a"
    canary = "ACCOUNT_CANARY_SECRET_7711"
    payloads = [
        b'{"usage":{"rolling":{"status":"ok","percent":NaN,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":1e999,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":-1,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":101,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":true,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":"50","resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"rate-limited\\u200b","percent":50,"resetsAt":null}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":50,"resetsAt":"2026-12-28T18:00:00Z\\u200b"}}}',
        b'{"usage":{"rolling":{"status":"ok","percent":50,"resetsAt":"not a date"}}}',
        b'{"usage":{}}',
        b'{"usage":{"rolling":null}}',
        b'[]',
    ]
    for body in payloads:
        with LocalServer(_reply(200, body)) as server:
            monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{server.url}/usage")
            api.call("key.set", name="OPENCODE_API_KEY", value=key)
            result = api.call("provider.usage", id="opencode-go", refresh=True)
            assert result["problem"] == "bad_reply", body
            assert result["meters"] == []
            assert key not in json.dumps(result)
            assert canary not in json.dumps(result)

    good = _go_payload()
    good["account"]["email"] = canary
    with LocalServer(_json_reply(good)) as server:
        monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{server.url}/usage")
        api.call("key.set", name="OPENCODE_API_KEY", value=key)
        result = api.call("provider.usage", id="opencode-go", refresh=True)
        assert result["problem"] is None
        raw = json.dumps(result)
        assert key not in raw and canary not in raw
        assert all(set(item) == {"name", "percent", "resets_at", "limited"} for item in result["meters"])
    assert key not in caplog.text
    assert canary not in caplog.text
    for path in (
        api.queue.db_path,
        Path(f"{api.queue.db_path}-wal"),
        Path(f"{api.queue.db_path}-shm"),
    ):
        if path.exists():
            data = path.read_bytes()
            assert key.encode() not in data
            assert canary.encode() not in data


def test_go_cache_refresh_invalidation_and_single_flight(
    api: Api, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with LocalServer(_json_reply(_go_payload())) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        first = api.call("provider.usage", id="opencode-go")
        second = api.call("provider.usage", id="opencode-go")
        assert first == second
        assert len(server.requests) == 1
        refreshed = api.call("provider.usage", id="opencode-go", refresh=True)
        assert refreshed["meters"] == first["meters"]
        assert len(server.requests) == 2

        before_models = api.core.models.generation
        before_usage = api.core.usage.generation
        api.call("key.set", name="OPENCODE_API_KEY", value="sk-go-NEW-1234567890")
        assert api.core.models.generation == before_models + 1
        assert api.core.usage.generation == before_usage + 1
        api.call("provider.usage", id="opencode-go")
        assert len(server.requests) == 3
        assert server.requests[-1]["headers"]["authorization"] == "Bearer sk-go-NEW-1234567890"

        api.call(
            "provider.save", id="opencode-go", kind="openai",
            base_url="https://opencode.ai/inference/go/openai/v1",
            api_key_env="OPENCODE_API_KEY",
        )
        api.call("provider.usage", id="opencode-go")
        assert len(server.requests) == 4
        api.call("key.clear", name="OPENCODE_API_KEY")
        assert api.call("provider.usage", id="opencode-go")["problem"] == "no_key"
        assert len(server.requests) == 4

    # Expiry and a failed refresh keeping the earlier values with their original time.
    clock = [100.0]
    with LocalServer(_json_reply(_go_payload())) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        api.core.usage._clock = lambda: clock[0]  # type: ignore[attr-defined]
        first = api.call("provider.usage", id="opencode-go", refresh=True)
        clock[0] += providerusage.CACHE_S + 1
        second = api.call("provider.usage", id="opencode-go")
        assert second["meters"] == first["meters"]
        assert len(server.requests) == 2
        with LocalServer(_reply(500, b"error")) as bad:
            monkeypatch.setattr(providerusage, "OPENCODE_USAGE_URL", f"{bad.url}/usage")
            stale = api.call("provider.usage", id="opencode-go", refresh=True)
            assert stale["meters"] == second["meters"]
            assert stale["fetched_at"] == second["fetched_at"]
            assert stale["problem"] == "unreachable"
            assert api.call("provider.usage", id="opencode-go") == second

    # Two calls at once share one request.
    started, release = threading.Event(), threading.Event()

    def slow(handler: BaseHTTPRequestHandler) -> None:
        started.set()
        release.wait(5)
        _json_reply(_go_payload())(handler)

    with LocalServer(slow) as server:
        _go_api(api, monkeypatch, f"{server.url}/usage")
        api.core.usage.invalidate()
        results: list[Any] = [None, None]

        def call(index: int) -> None:
            client = RpcClient(api.socket_path, timeout=20).connect()
            try:
                results[index] = client.call("provider.usage", {"id": "opencode-go"})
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
        assert results[0]["problem"] is None
        assert len(server.requests) == 1


def _fake_usage_claude(tmp_path: Path) -> tuple[Path, Path, Path]:
    folder = tmp_path / "fake-claude-usage"
    folder.mkdir()
    script = folder / "claude"
    mode = folder / "mode"
    log = folder / "log.jsonl"
    mode.write_text("good", encoding="utf-8")
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"log = {str(log)!r}\n"
        f"mode = open({str(mode)!r}, encoding='utf-8').read().strip()\n"
        "stdin = sys.stdin.read()\n"
        "with open(log, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'stdin': stdin, "
        "'env': sorted(os.environ), 'cwd': os.getcwd()}) + '\\n')\n"
        "if mode == 'hang':\n"
        "    time.sleep(5)\n"
        "if mode == 'exit1':\n"
        "    sys.exit(1)\n"
        "if mode == 'garbage':\n"
        "    print('not json')\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', "
        "'session_id': 'SESSION_CANARY', 'account': {'email': 'ACCOUNT_CANARY'}}))\n"
        "if mode == 'missing':\n"
        "    print(json.dumps({'type': 'assistant', 'message': {'content': "
        "[{'type': 'text', 'text': 'ACCOUNT_TEXT_CANARY'}]}}))\n"
        "    sys.exit(0)\n"
        "if mode == 'null_report':\n"
        "    print(json.dumps({'type': 'assistant', 'usage_report': None}))\n"
        "    sys.exit(0)\n"
        "if mode == 'other_shape':\n"
        "    print(json.dumps({'type': 'assistant', 'usage_report': "
        "{'rate_limits': None}}))\n"
        "    sys.exit(0)\n"
        "if mode == 'hostile':\n"
        "    print('{\"type\":\"assistant\",\"usage_report\":{\"rate_limits\":"
        "{\"limits\":[{\"kind\":\"session\",\"percent\":NaN,\"resets_at\":null,"
        "\"severity\":\"normal\"}]}}}')\n"
        "    sys.exit(0)\n"
        "if mode == 'hostile_text':\n"
        "    print(json.dumps({'type': 'assistant', 'usage_report': "
        "{'rate_limits': {'limits': [{'kind': 'session', 'percent': 50, "
        "'resets_at': '2026-12-28T18:00:00Z\\u200b', 'severity': 'normal'}]}}}))\n"
        "    sys.exit(0)\n"
        "if mode == 'limit':\n"
        "    limits = [\n"
        "        {'kind': 'session', 'group': 'session', 'percent': 60, "
        "'resets_at': '2026-12-28T18:00:00Z', 'scope': None, "
        "'severity': 'normal', 'is_active': True},\n"
        "        {'kind': 'weekly_all', 'group': 'weekly', 'percent': 100, "
        "'resets_at': '2027-01-04T00:00:00Z', 'scope': None, "
        "'severity': 'critical', 'is_active': False},\n"
        "    ]\n"
        "else:\n"
        "    limits = [\n"
        "        {'kind': 'session', 'group': 'session', 'percent': 37.5, "
        "'resets_at': '2026-12-28T18:00:00Z', 'scope': None, "
        "'severity': 'normal', 'is_active': True},\n"
        "        {'kind': 'weekly_all', 'group': 'weekly', 'percent': 80, "
        "'resets_at': '2027-01-04T00:00:00Z', 'scope': None, "
        "'severity': 'warning', 'is_active': False},\n"
        "        {'kind': 'weekly_scoped', 'group': 'weekly', 'percent': 55, "
        "'resets_at': '2027-01-04T00:00:00Z', 'scope': "
        "{'model': {'display_name': 'ACCOUNT_SCOPE_CANARY'}}, "
        "'severity': 'normal', 'is_active': False},\n"
        "    ]\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': "
        "[{'type': 'text', 'text': 'ACCOUNT_TEXT_CANARY'}]}, "
        "'usage_report': {'session': {'total_cost_usd': 99.5}, "
        "'rate_limits': {'limits': limits, 'extra_usage': {'used_credits': 42}}}}))\n"
        "print(json.dumps({'type': 'result', 'result': 'ACCOUNT_RESULT_CANARY', "
        "'session_id': 'SESSION_CANARY'}))\n",
    )
    script.chmod(0o755)
    return script, mode, log


def test_claude_usage_mapping_argv_isolation_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    script, mode, log = _fake_usage_claude(tmp_path)
    config_toml = (
        "[providers.claude-usage]\nharness = \"claude-code\"\n"
        f"binary = {json.dumps(str(script))}\n"
    )
    api = Api(tmp_path / "srv", monkeypatch, config_toml=config_toml).start()
    try:
        api.env["PROVIDER_USAGE_SECRET_ENV"] = "ENV_CANARY_VALUE"
        result = api.call("provider.usage", id="claude-usage")
        assert result["problem"] is None
        assert result["fetched_at"] is not None
        assert result["meters"] == [
            {
                "name": "session", "percent": 37.5,
                "resets_at": "2026-12-28T18:00:00.000000+00:00", "limited": False,
            },
            {
                "name": "weekly", "percent": 80.0,
                "resets_at": "2027-01-04T00:00:00.000000+00:00", "limited": False,
            },
        ]
        raw = json.dumps(result)
        for canary in (
            "ACCOUNT_CANARY", "ACCOUNT_TEXT_CANARY", "ACCOUNT_SCOPE_CANARY",
            "ACCOUNT_RESULT_CANARY", "SESSION_CANARY",
        ):
            assert canary not in raw
            assert canary not in caplog.text
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        assert len(lines) == 1
        call = lines[0]
        assert call["argv"] == [
            "-p", "/usage", "--output-format", "stream-json", "--verbose",
            "--restricted", "--strict-mcp-config", "--tools", "",
            "--no-session-persistence", "--no-chrome",
        ]
        assert "--disable-slash-commands" not in call["argv"]
        assert "--input-format" not in call["argv"]
        assert call["stdin"] == ""
        assert "PROVIDER_USAGE_SECRET_ENV" not in call["env"]
        assert "ENV_CANARY_VALUE" not in json.dumps(call)
        assert Path(call["cwd"]).resolve() == api.state.resolve()

        # Cached until refresh, and refreshed on demand.
        mode.write_text("limit", encoding="utf-8")
        cached = api.call("provider.usage", id="claude-usage")
        assert cached["meters"] == result["meters"]
        assert len(log.read_text().splitlines()) == 1
        limited = api.call("provider.usage", id="claude-usage", refresh=True)
        assert limited["meters"] == [
            {
                "name": "session", "percent": 60.0,
                "resets_at": "2026-12-28T18:00:00.000000+00:00", "limited": False,
            },
            {
                "name": "weekly", "percent": 100.0,
                "resets_at": "2027-01-04T00:00:00.000000+00:00", "limited": True,
            },
        ]
        assert len(log.read_text().splitlines()) == 2
    finally:
        api.close()


def test_claude_problems_not_offered_hostile_and_missing_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, mode, log = _fake_usage_claude(tmp_path)
    config_toml = (
        "[providers.claude-usage]\nharness = \"claude-code\"\n"
        f"binary = {json.dumps(str(script))}\n"
    )
    api = Api(tmp_path / "srv", monkeypatch, config_toml=config_toml).start()
    try:
        for name in ("missing", "null_report", "other_shape"):
            mode.write_text(name, encoding="utf-8")
            result = api.call("provider.usage", id="claude-usage", refresh=True)
            assert result == {
                "meters": [], "fetched_at": None, "problem": "not_offered",
            }, name
        for name in ("exit1", "garbage", "hostile", "hostile_text"):
            mode.write_text(name, encoding="utf-8")
            result = api.call("provider.usage", id="claude-usage", refresh=True)
            assert result["problem"] == "not_offered", name
        mode.write_text("hang", encoding="utf-8")
        old_timeout = providerusage.CLI_TIMEOUT_S
        providerusage.CLI_TIMEOUT_S = 0.3
        try:
            timed = api.call("provider.usage", id="claude-usage", refresh=True)
        finally:
            providerusage.CLI_TIMEOUT_S = old_timeout
        assert timed["problem"] == "timeout"
    finally:
        api.close()

    missing_config = (
        "[providers.claude-usage]\nharness = \"claude-code\"\n"
        'binary = "/nonexistent/claude-for-usage-test"\n'
    )
    api2 = Api(tmp_path / "srv2", monkeypatch, config_toml=missing_config).start()
    try:
        missing = api2.call("provider.usage", id="claude-usage")
        assert missing == {
            "meters": [], "fetched_at": None, "problem": "unreachable",
        }
    finally:
        api2.close()


def test_a_critical_claude_limit_is_reached_only_at_100() -> None:
    def limited(percent: float) -> bool:
        row = {"kind": "session", "percent": percent, "resets_at": None, "severity": "critical"}
        event = {"type": "assistant", "usage_report": {"rate_limits": {"limits": [row]}}}
        return providerusage._claude_meters([event])[0]["limited"]

    assert [limited(95), limited(100)] == [False, True]
