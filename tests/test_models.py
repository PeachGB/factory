from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx2
import pytest

from factory_graph.contracts import ModelRef, Usage
from factory_graph.harness.models import (
    USER_AGENT,
    AnthropicClient,
    ContextTooLong,
    ModelRejected,
    ModelUnavailable,
    OpenAICompatibleClient,
)


def _sse(events: list[dict[str, Any]]) -> bytes:
    chunks = []
    for event in events:
        chunks.append(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n")
    return "".join(chunks).encode()


def _anthropic_events(
    blocks: list[dict[str, Any]] | None = None,
    *,
    stop_reason: str = "end_turn",
    input_tokens: int = 12,
    output_tokens: int = 4,
    cache_read: int = 2,
    cache_creation: int = 0,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [{
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 1,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            },
        },
    }]
    for index, block in enumerate(blocks or [{"type": "text", "text": "hello"}]):
        kind = block["type"]
        if kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
        elif kind == "text":
            start = {"type": "text", "text": ""}
        elif kind == "tool_use":
            start = {
                "type": "tool_use", "id": block["id"],
                "name": block["name"], "input": {},
            }
        else:
            raise AssertionError(kind)
        events.append({
            "type": "content_block_start", "index": index, "content_block": start,
        })
        if kind == "thinking":
            events.append({
                "type": "content_block_delta", "index": index,
                "delta": {"type": "thinking_delta", "thinking": block["thinking"]},
            })
            events.append({
                "type": "content_block_delta", "index": index,
                "delta": {"type": "signature_delta", "signature": block["signature"]},
            })
        elif kind == "text":
            events.append({
                "type": "content_block_delta", "index": index,
                "delta": {"type": "text_delta", "text": block["text"]},
            })
        elif kind == "tool_use":
            raw = block.get("partial_json", json.dumps(block.get("input", {})))
            events.append({
                "type": "content_block_delta", "index": index,
                "delta": {"type": "input_json_delta", "partial_json": raw},
            })
        events.append({"type": "content_block_stop", "index": index})
    events.append({
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens},
    })
    events.append({"type": "message_stop"})
    return events


def _anthropic_client(handler) -> AnthropicClient:
    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    return AnthropicClient(
        "test-key",
        base_url="https://anthropic.example.invalid",
        max_retries=0,
        http_client=http,
    )


def _openai_client(handler, *, session_header: str | None = None) -> OpenAICompatibleClient:
    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    return OpenAICompatibleClient(
        "test-key",
        base_url="https://openai.example.invalid/v1",
        session_header=session_header,
        max_retries=0,
        http_client=http,
    )


def _openai_body(
    message: dict[str, Any],
    *,
    finish_reason: str = "stop",
    prompt_tokens: int = 20,
    completion_tokens: int = 5,
    cached_tokens: int = 3,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl_1",
        "object": "chat.completion",
        "created": 123,
        "model": "deepseek-test",
        "choices": [{
            "index": 0,
            "finish_reason": finish_reason,
            "message": {"role": "assistant", **message},
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
        },
    }


def test_anthropic_request_construction_and_thinking_round_trip() -> None:
    bodies: list[dict[str, Any]] = []
    headers: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        headers.append(request.headers)
        events = _anthropic_events([
            {
                "type": "thinking",
                "thinking": "consider the file",
                "signature": "sig==+/byte-identical",
            },
            {"type": "text", "text": "Checking."},
            {
                "type": "tool_use", "id": "tu_1", "name": "read_file",
                "input": {"path": "a.txt"},
            },
        ], stop_reason="tool_use")
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(events),
        )

    client = _anthropic_client(handler)
    ref = ModelRef("anthropic", "claude-test", "high")
    tools = [{
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }]
    reply = client.complete(
        "SYSTEM", [{"kind": "user", "text": "read it"}], tools, ref,
        64000, "sess-1", 45,
    )
    body = bodies[0]
    assert body["model"] == "claude-test"
    assert body["max_tokens"] == 64000
    assert body["system"] == "SYSTEM"
    assert body["messages"] == [{"role": "user", "content": "read it"}]
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "high"}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["stream"] is True
    assert body["tools"] == [{
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
        "eager_input_streaming": True,
    }]
    for absent in ("tool_choice", "temperature", "top_p", "top_k"):
        assert absent not in body
    assert headers[0]["authorization"] == "Bearer test-key"
    assert headers[0]["anthropic-version"]

    assert reply.stop == "tool_use"
    assert reply.text == "Checking."
    assert reply.usage == Usage(input_tokens=14, output_tokens=4, cache_read_tokens=2)
    assert reply.usage.cache_read_tokens <= reply.usage.input_tokens
    assert reply.tool_calls[0].id == "tu_1"
    assert reply.tool_calls[0].name == "read_file"
    assert reply.tool_calls[0].arguments == {"path": "a.txt"}
    assert reply.tool_calls[0].invalid is False
    assert reply.raw == {
        "role": "assistant",
        "content": [
            {
                "type": "thinking",
                "thinking": "consider the file",
                "signature": "sig==+/byte-identical",
            },
            {"type": "text", "text": "Checking."},
            {
                "type": "tool_use",
                "id": "tu_1",
                "name": "read_file",
                "input": {"path": "a.txt"},
            },
        ],
    }

    client.complete(
        "SYSTEM",
        [
            {"kind": "user", "text": "read it"},
            {"kind": "assistant", "raw": reply.raw},
            {
                "kind": "tool_results",
                "results": [{"id": "tu_1", "text": "file body", "is_error": False}],
            },
        ],
        tools, ref, 64000, "sess-1", 45,
    )
    second = bodies[1]["messages"]
    assert second[1]["role"] == "assistant"
    thinking = second[1]["content"][0]
    assert thinking == {
        "type": "thinking",
        "thinking": "consider the file",
        "signature": "sig==+/byte-identical",
    }
    assert second[1]["content"] == reply.raw["content"]
    assert second[2] == {
        "role": "user",
        "content": [{
            "type": "tool_result",
            "tool_use_id": "tu_1",
            "content": "file body",
            "is_error": False,
        }],
    }


def test_anthropic_usage_input_tokens_includes_cached_tokens() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        events = _anthropic_events(
            [{"type": "text", "text": "ok"}],
            input_tokens=10,
            output_tokens=4,
            cache_read=3,
            cache_creation=5,
        )
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(events),
        )

    reply = _anthropic_client(handler).complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("anthropic", "claude-test"), 100, "s", 10,
    )
    assert reply.usage == Usage(input_tokens=18, output_tokens=4, cache_read_tokens=3)
    assert reply.usage.cache_read_tokens <= reply.usage.input_tokens


def test_anthropic_effort_omitted_when_unset() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_anthropic_events()),
        )

    client = _anthropic_client(handler)
    client.complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("anthropic", "claude-test"), 100, "s", 10,
    )
    assert "output_config" not in bodies[0]


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "end"),
        ("stop_sequence", "end"),
        ("max_tokens", "length"),
        ("refusal", "refusal"),
    ],
)
def test_anthropic_stop_mapping(stop_reason: str, expected: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_anthropic_events([
                {"type": "text", "text": "ok"},
            ], stop_reason=stop_reason)),
        )

    reply = _anthropic_client(handler).complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("anthropic", "claude-test"), 100, "s", 10,
    )
    assert reply.stop == expected


def test_anthropic_invalid_tool_json_retries_twice_then_rejects() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        events = _anthropic_events([
            {
                "type": "tool_use", "id": "tu_bad", "name": "read_file",
                "partial_json": "not json",
            },
        ], stop_reason="tool_use")
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(events),
        )

    with pytest.raises(ModelRejected):
        _anthropic_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("anthropic", "claude-test"), 100, "s", 10,
        )
    assert attempts == 3


def test_anthropic_invalid_tool_json_retry_can_succeed() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            events = _anthropic_events([
                {
                    "type": "tool_use", "id": "tu_bad", "name": "read_file",
                    "partial_json": "not json",
                },
            ], stop_reason="tool_use")
        else:
            events = _anthropic_events([
                {
                    "type": "tool_use", "id": "tu_ok", "name": "read_file",
                    "input": {"path": "ok.txt"},
                },
            ], stop_reason="tool_use")
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(events),
        )

    reply = _anthropic_client(handler).complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("anthropic", "claude-test"), 100, "s", 10,
    )
    assert attempts == 2
    assert reply.tool_calls[0].arguments == {"path": "ok.txt"}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}},
         ModelUnavailable),
        (402, {"type": "error", "error": {"type": "billing_error", "message": "pay"}},
         ModelUnavailable),
        (401, {"type": "error", "error": {"type": "authentication_error", "message": "key"}},
         ModelUnavailable),
        (403, {"type": "error", "error": {"type": "permission_error", "message": "no"}},
         ModelUnavailable),
        (500, {"type": "error", "error": {"type": "api_error", "message": "boom"}},
         ModelUnavailable),
        (529, {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
         ModelUnavailable),
        (413, {"type": "error", "error": {"type": "invalid_request_error", "message": "big"}},
         ContextTooLong),
        (
            400,
            {"type": "error", "error": {
                "type": "invalid_request_error", "message": "too long",
                "details": {"error_code": "prompt_too_long"},
            }},
            ContextTooLong,
        ),
        (
            400,
            {"type": "error", "error": {
                "type": "invalid_request_error",
                "message": "prompt is too long: 210000 tokens > 200000 maximum",
            }},
            ContextTooLong,
        ),
        (
            400,
            {"type": "error", "error": {
                "type": "invalid_request_error", "message": "bad schema",
            }},
            ModelRejected,
        ),
        (
            404,
            {"type": "error", "error": {
                "type": "not_found_error", "message": "missing",
            }},
            ModelUnavailable,
        ),
    ],
)
def test_anthropic_error_classification(status: int, body: dict[str, Any], expected: type) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=body)

    with pytest.raises(expected):
        _anthropic_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("anthropic", "claude-test"), 100, "s", 10,
        )


def test_anthropic_connection_error_is_unavailable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    with pytest.raises(ModelUnavailable):
        _anthropic_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("anthropic", "claude-test"), 100, "s", 10,
        )


def test_openai_request_construction_and_reasoning_round_trip() -> None:
    bodies: list[dict[str, Any]] = []
    headers: list[httpx2.Headers] = []
    responses = [
        _openai_body(
            {
                "content": "Checking.",
                "reasoning_content": "hidden chain of thought",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                }],
            },
            finish_reason="tool_calls",
            prompt_tokens=20,
            completion_tokens=5,
            cached_tokens=3,
        ),
        _openai_body({"content": "done"}, finish_reason="stop"),
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        headers.append(request.headers)
        return httpx2.Response(200, json=responses[len(bodies) - 1])

    client = _openai_client(handler, session_header="x-opencode-session")
    ref = ModelRef("opencode-go", "deepseek-test")
    tools = [{
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }]
    reply = client.complete(
        "SYSTEM", [{"kind": "user", "text": "read it"}], tools, ref,
        64000, "sess-9", 30,
    )
    body = bodies[0]
    assert body["model"] == "deepseek-test"
    assert body["max_tokens"] == 64000
    assert "stream" not in body
    assert body["messages"] == [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "read it"},
    ]
    assert body["tools"] == [{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    }]
    assert headers[0]["user-agent"] == USER_AGENT
    assert headers[0]["x-opencode-session"] == "sess-9"
    assert headers[0]["authorization"] == "Bearer test-key"

    assert reply.stop == "tool_use"
    assert reply.text == "Checking."
    assert reply.usage == Usage(input_tokens=20, output_tokens=5, cache_read_tokens=3)
    assert reply.raw["reasoning_content"] == "hidden chain of thought"
    assert reply.raw["tool_calls"][0]["id"] == "call_1"
    assert reply.tool_calls[0].arguments == {"path": "a.txt"}
    assert reply.tool_calls[0].invalid is False

    client.complete(
        "SYSTEM",
        [
            {"kind": "user", "text": "read it"},
            {"kind": "assistant", "raw": reply.raw},
            {
                "kind": "tool_results",
                "results": [
                    {"id": "call_1", "text": "file body", "is_error": False},
                    {"id": "call_2", "text": "bad path", "is_error": True},
                ],
            },
        ],
        tools, ref, 64000, "sess-9", 30,
    )
    messages = bodies[1]["messages"]
    assert messages[1] == {"role": "user", "content": "read it"}
    assert messages[2]["role"] == "assistant"
    assert messages[2]["reasoning_content"] == "hidden chain of thought"
    assert messages[2]["tool_calls"] == reply.raw["tool_calls"]
    assert messages[3] == {
        "role": "tool", "tool_call_id": "call_1", "content": "file body",
    }
    assert messages[4] == {
        "role": "tool", "tool_call_id": "call_2", "content": "bad path",
    }
    assert headers[1]["x-opencode-session"] == "sess-9"


def test_openai_no_session_header_when_not_configured() -> None:
    headers: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        headers.append(request.headers)
        return httpx2.Response(200, json=_openai_body({"content": "ok"}))

    client = _openai_client(handler)
    client.complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("openai", "m"), 100, "sess-abc", 10,
    )
    assert "x-opencode-session" not in headers[0]
    assert headers[0]["user-agent"] == USER_AGENT


def test_openai_invalid_tool_arguments_flagged_not_raised() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_openai_body({
            "content": None,
            "tool_calls": [
                {
                    "id": "call_bad",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{not json"},
                },
                {
                    "id": "call_ok",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'},
                },
            ],
        }, finish_reason="tool_calls"))

    reply = _openai_client(handler).complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("opencode-go", "m"), 100, "s", 10,
    )
    assert reply.stop == "tool_use"
    assert reply.tool_calls[0].id == "call_bad"
    assert reply.tool_calls[0].name == "read_file"
    assert reply.tool_calls[0].invalid is True
    assert reply.tool_calls[0].arguments == {}
    assert reply.tool_calls[1].invalid is False
    assert reply.tool_calls[1].arguments == {"path": "b.txt"}


_ONE_TOOL_CALL = [{
    "id": "call_1",
    "type": "function",
    "function": {"name": "list_dir", "arguments": "{}"},
}]


@pytest.mark.parametrize(
    ("finish_reason", "message", "expected"),
    [
        ("stop", {"content": "done"}, "end"),
        ("stop", {"content": None, "tool_calls": _ONE_TOOL_CALL}, "tool_use"),
        ("length", {"content": None, "tool_calls": _ONE_TOOL_CALL}, "length"),
        ("length", {"content": "cut"}, "length"),
        ("content_filter", {"content": None}, "refusal"),
        ("stop", {"content": None, "refusal": "nope"}, "refusal"),
    ],
)
def test_openai_stop_mapping(
    finish_reason: str, message: dict[str, Any], expected: str,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=_openai_body(message, finish_reason=finish_reason))

    reply = _openai_client(handler).complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("opencode-go", "m"), 100, "s", 10,
    )
    assert reply.stop == expected


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, {"error": {"message": "slow", "type": "rate_limit_error", "code": None}},
         ModelUnavailable),
        (402, {"error": {"message": "pay", "type": "billing_error", "code": None}},
         ModelUnavailable),
        (401, {"error": {"message": "key", "type": "authentication_error", "code": None}},
         ModelUnavailable),
        (403, {"error": {"message": "no", "type": "permission_error", "code": None}},
         ModelUnavailable),
        (500, {"error": {"message": "boom", "type": "server_error", "code": None}},
         ModelUnavailable),
        (503, {"error": {"message": "down", "type": "server_error", "code": None}},
         ModelUnavailable),
        (413, {"error": {"message": "big", "type": "invalid_request_error", "code": None}},
         ContextTooLong),
        (
            400,
            {"error": {
                "message": "too long", "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }},
            ContextTooLong,
        ),
        (
            400,
            {"error": {
                "message": "prompt is too long: 210000 tokens > 200000 maximum",
                "type": "invalid_request_error", "code": None,
            }},
            ContextTooLong,
        ),
        (
            400,
            {"error": {
                "message": "bad schema", "type": "invalid_request_error",
                "code": None,
            }},
            ModelRejected,
        ),
        (404, {"error": {"message": "model gone", "type": "invalid_request_error", "code": None}},
         ModelUnavailable),
        (
            422,
            {"error": {
                "message": "bad", "type": "invalid_request_error", "code": None,
            }},
            ModelRejected,
        ),
    ],
)
def test_openai_error_classification(status: int, body: dict[str, Any], expected: type) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=body)

    with pytest.raises(expected):
        _openai_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("opencode-go", "m"), 100, "s", 10,
        )


@pytest.mark.parametrize("exc_type", [httpx2.ConnectError, httpx2.ReadTimeout])
def test_openai_transport_errors_are_unavailable(exc_type: type[Exception]) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise exc_type("network", request=request)

    with pytest.raises(ModelUnavailable):
        _openai_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("opencode-go", "m"), 100, "s", 10,
        )


@pytest.mark.parametrize(
    ("status", "body", "permanent"),
    [
        (401, {"type": "error", "error": {"type": "authentication_error", "message": "key"}}, True),
        (403, {"type": "error", "error": {"type": "permission_error", "message": "no"}}, True),
        (404, {"type": "error", "error": {"type": "not_found_error", "message": "model"}}, True),
        (402, {"type": "error", "error": {"type": "billing_error", "message": "pay"}}, False),
        (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}}, False),
        (500, {"type": "error", "error": {"type": "api_error", "message": "boom"}}, False),
    ],
)
def test_anthropic_unavailable_permanence(
    status: int, body: dict[str, Any], permanent: bool,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=body)

    with pytest.raises(ModelUnavailable) as excinfo:
        _anthropic_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("anthropic", "claude-test"), 100, "s", 10,
        )
    assert excinfo.value.permanent is permanent


@pytest.mark.parametrize(
    ("status", "body", "permanent"),
    [
        (401, {"error": {"message": "key", "type": "authentication_error", "code": None}}, True),
        (403, {"error": {"message": "no", "type": "permission_error", "code": None}}, True),
        (404, {"error": {"message": "model", "type": "not_found_error", "code": None}}, True),
        (402, {"error": {"message": "pay", "type": "billing_error", "code": None}}, False),
        (429, {"error": {"message": "slow", "type": "rate_limit_error", "code": None}}, False),
        (503, {"error": {"message": "down", "type": "server_error", "code": None}}, False),
    ],
)
def test_openai_unavailable_permanence(
    status: int, body: dict[str, Any], permanent: bool,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=body)

    with pytest.raises(ModelUnavailable) as excinfo:
        _openai_client(handler).complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("opencode-go", "m"), 100, "s", 10,
        )
    assert excinfo.value.permanent is permanent


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_connection_error_is_not_permanent(client_kind: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    client = (
        _anthropic_client(handler) if client_kind == "anthropic"
        else _openai_client(handler)
    )
    with pytest.raises(ModelUnavailable) as excinfo:
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("p", "m"), 100, "s", 10,
        )
    assert excinfo.value.permanent is False


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_call_timeout_includes_retries(client_kind: str) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.ReadTimeout("slow", request=request)

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    if client_kind == "anthropic":
        client = AnthropicClient(
            "test-key",
            base_url="https://anthropic.example.invalid",
            max_retries=2,
            http_client=http,
        )
    else:
        client = OpenAICompatibleClient(
            "test-key",
            base_url="https://openai.example.invalid/v1",
            max_retries=2,
            http_client=http,
        )
    started = time.monotonic()
    with pytest.raises(ModelUnavailable):
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("p", "m"), 100, "s", 0.25,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 0.8, elapsed
    assert attempts <= 3


def test_openai_retries_still_work_within_budget() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx2.Response(503, json={"error": {
                "message": "busy", "type": "server_error", "code": None,
            }})
        return httpx2.Response(200, json=_openai_body({"content": "ok"}))

    client = OpenAICompatibleClient(
        "test-key",
        base_url="https://openai.example.invalid/v1",
        max_retries=2,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    reply = client.complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("p", "m"), 100, "s", 5,
    )
    assert attempts == 2
    assert reply.text == "ok"


def test_reasoning_effort_sent_only_when_provider_supports_it() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=_openai_body({"content": "ok"}))

    def make(*, supports: bool) -> OpenAICompatibleClient:
        return OpenAICompatibleClient(
            "test-key",
            base_url="https://openai.example.invalid/v1",
            supports_reasoning_effort=supports,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        )

    ref = ModelRef("opencode-go", "deepseek-test", "high")
    make(supports=False).complete(
        "S", [{"kind": "user", "text": "x"}], [], ref, 100, "s", 5,
    )
    assert "reasoning_effort" not in bodies[-1]
    make(supports=True).complete(
        "S", [{"kind": "user", "text": "x"}], [], ref, 100, "s", 5,
    )
    assert bodies[-1]["reasoning_effort"] == "high"
    make(supports=True).complete(
        "S", [{"kind": "user", "text": "x"}], [], ModelRef("opencode-go", "m"),
        100, "s", 5,
    )
    assert "reasoning_effort" not in bodies[-1]


def test_openai_replays_reasoning_only_assistant_with_empty_content() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx2.Response(200, json=_openai_body(
                {"content": None, "reasoning_content": "only thinking"},
                finish_reason="length",
            ))
        return httpx2.Response(200, json=_openai_body({"content": "done"}))

    client = _openai_client(handler)
    ref = ModelRef("opencode-go", "deepseek-test")
    first = client.complete(
        "S", [{"kind": "user", "text": "x"}], [], ref, 100, "s", 5,
    )
    assert first.raw == {"role": "assistant", "reasoning_content": "only thinking"}
    second = client.complete(
        "S",
        [
            {"kind": "user", "text": "x"},
            {"kind": "assistant", "raw": first.raw},
            {"kind": "user", "text": "continue"},
        ],
        [], ref, 100, "s", 5,
    )
    assert second.text == "done"
    replayed = bodies[1]["messages"][2]
    assert replayed["role"] == "assistant"
    assert replayed["content"] == ""
    assert replayed["reasoning_content"] == "only thinking"


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_non_utf8_text_is_sent_with_backslashreplace(client_kind: str) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        json.loads(request.content)
        captured.append(json.loads(request.content))
        if client_kind == "anthropic":
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse(_anthropic_events()),
            )
        return httpx2.Response(200, json=_openai_body({"content": "ok"}))

    if client_kind == "anthropic":
        client: Any = _anthropic_client(handler)
    else:
        client = _openai_client(handler)
    reply = client.complete(
        "S with \udcff", [{"kind": "user", "text": "bad \udcff name"}],
        [], ModelRef("p", "m"), 100, "s", 5,
    )
    assert reply.text
    body = captured[-1]
    if client_kind == "anthropic":
        assert body["system"] == "S with \\udcff"
        assert body["messages"][0]["content"] == "bad \\udcff name"
    else:
        assert body["messages"][0]["content"] == "S with \\udcff"
        assert body["messages"][1]["content"] == "bad \\udcff name"


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_provider_error_text_is_capped_at_500_chars(client_kind: str) -> None:
    huge = "e" * 100_000

    def handler(request: httpx2.Request) -> httpx2.Response:
        if client_kind == "anthropic":
            return httpx2.Response(503, json={
                "type": "error",
                "error": {"type": "api_error", "message": huge},
            })
        return httpx2.Response(503, json={
            "error": {"message": huge, "type": "server_error", "code": None},
        })

    client: Any = (
        _anthropic_client(handler) if client_kind == "anthropic"
        else _openai_client(handler)
    )
    with pytest.raises(ModelUnavailable) as excinfo:
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("p", "m"), 100, "s", 10,
        )
    message = str(excinfo.value)
    assert len(message) <= 500
    assert "503" in message


def test_openai_hard_deadline_holds_when_response_trickles() -> None:
    payload = json.dumps(_openai_body({"content": "late"})).encode()

    class Trickle(httpx2.SyncByteStream):
        def __iter__(self):
            third = max(1, len(payload) // 3)
            for start in range(0, len(payload), third):
                time.sleep(0.5)
                yield payload[start:start + third]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "application/json"}, stream=Trickle(),
        )

    client = _openai_client(handler)
    started = time.monotonic()
    with pytest.raises(ModelUnavailable):
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("opencode-go", "m"), 100, "s", 0.3,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 0.9, elapsed


def test_anthropic_hard_deadline_holds_when_response_trickles() -> None:
    events = _sse(_anthropic_events())
    split = max(1, len(events) // 3)

    class Trickle(httpx2.SyncByteStream):
        def __iter__(self):
            for start in range(0, len(events), split):
                time.sleep(0.5)
                yield events[start:start + split]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Trickle(),
        )

    client = _anthropic_client(handler)
    started = time.monotonic()
    with pytest.raises(ModelUnavailable):
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("anthropic", "m"), 100, "s", 0.3,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 0.9, elapsed


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_retry_after_fits_waits_and_retries(client_kind: str) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if client_kind == "anthropic":
                return httpx2.Response(
                    429, headers={"Retry-After": "1"},
                    json={"type": "error", "error": {
                        "type": "rate_limit_error", "message": "slow",
                    }},
                )
            return httpx2.Response(
                429, headers={"Retry-After": "1"},
                json={"error": {
                    "message": "slow", "type": "rate_limit_error", "code": None,
                }},
            )
        if client_kind == "anthropic":
            return httpx2.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_sse(_anthropic_events()),
            )
        return httpx2.Response(200, json=_openai_body({"content": "ok"}))

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    if client_kind == "anthropic":
        client: Any = AnthropicClient(
            "test-key", base_url="https://anthropic.example.invalid",
            max_retries=2, http_client=http,
        )
    else:
        client = OpenAICompatibleClient(
            "test-key", base_url="https://openai.example.invalid/v1",
            max_retries=2, http_client=http,
        )
    started = time.monotonic()
    reply = client.complete(
        "S", [{"kind": "user", "text": "x"}], [],
        ModelRef("p", "m"), 100, "s", 5,
    )
    elapsed = time.monotonic() - started
    assert reply.text
    assert attempts == 2
    assert elapsed >= 0.9, elapsed
    assert elapsed < 3.0, elapsed


@pytest.mark.parametrize(("delay", "timeout_s"), [("30", 2), ("90", 3600)])
@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_retry_after_too_long_fails_at_once_with_delay_in_reason(
    client_kind: str, delay: str, timeout_s: int,
) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if client_kind == "anthropic":
            return httpx2.Response(
                429, headers={"Retry-After": delay},
                json={"type": "error", "error": {
                    "type": "rate_limit_error", "message": "slow",
                }},
            )
        return httpx2.Response(
            429, headers={"Retry-After": delay},
            json={"error": {
                "message": "slow", "type": "rate_limit_error", "code": None,
            }},
        )

    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    if client_kind == "anthropic":
        client: Any = AnthropicClient(
            "test-key", base_url="https://anthropic.example.invalid",
            max_retries=2, http_client=http,
        )
    else:
        client = OpenAICompatibleClient(
            "test-key", base_url="https://openai.example.invalid/v1",
            max_retries=2, http_client=http,
        )
    started = time.monotonic()
    with pytest.raises(ModelUnavailable) as excinfo:
        client.complete(
            "S", [{"kind": "user", "text": "x"}], [],
            ModelRef("p", "m"), 100, "s", timeout_s,
        )
    elapsed = time.monotonic() - started
    assert attempts == 1
    assert elapsed < 0.7, elapsed
    message = str(excinfo.value)
    assert "Retry-After" in message
    assert delay in message
    assert excinfo.value.permanent is False


@pytest.mark.parametrize("client_kind", ["anthropic", "openai"])
def test_a_provider_that_never_answers_is_unavailable_and_not_permanent(client_kind: str) -> None:
    release = threading.Event()

    def handler(request: httpx2.Request) -> httpx2.Response:
        release.wait(10)
        raise httpx2.ReadTimeout("slow", request=request)

    client = _anthropic_client(handler) if client_kind == "anthropic" else _openai_client(handler)
    started = time.monotonic()
    try:
        with pytest.raises(ModelUnavailable) as caught:
            client.complete("S", [{"kind": "user", "text": "x"}], [], ModelRef("p", "m"), 100, "s", 0.1)
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert caught.value.permanent is False
    assert "timed out" in str(caught.value)
