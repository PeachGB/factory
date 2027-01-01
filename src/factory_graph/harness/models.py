"""Model clients for the native harness.

Both clients translate the neutral segment history into their provider's
message shape and keep provider assistant messages as plain JSON so they can
be replayed unchanged. Exceptions are classified by class and status code, plus
the documented "prompt is too long" marker for HTTP 400.
"""
from __future__ import annotations

import email.utils
import json
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Sequence

import httpx2

from factory_graph import __version__
from factory_graph.contracts import ModelRef, Usage

from .errors import MAX_ERROR_CHARS, cap_text, utf8_safe as _utf8_safe

StopReason = Literal["end", "tool_use", "length", "refusal"]

USER_AGENT = f"factory-graph/{__version__}"

# Stable machine-readable markers providers use for a context-window failure.
_CONTEXT_MARKERS = frozenset({
    "context_length_exceeded",
    "context_window_exceeded",
    "model_context_window_exceeded",
    "prompt_too_long",
    "too_many_tokens",
    "max_context_length",
})

_UNAVAILABLE_STATUS = frozenset({401, 402, 403, 404, 429})


class ModelError(Exception):
    """Base for provider failures a harness turns into a non-OK status."""

    def __init__(self, message: str = "") -> None:
        super().__init__(cap_text(str(message), MAX_ERROR_CHARS))


class ModelUnavailable(ModelError):
    """Rate limit, billing, auth, outage, connection or timeout."""

    def __init__(self, message: str = "", *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = bool(permanent)


class ModelRejected(ModelError):
    """The provider rejected the request for a non-context reason."""


class ContextTooLong(ModelError):
    """The prompt did not fit in the model's context window."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    invalid: bool = False


@dataclass(frozen=True)
class Reply:
    raw: dict[str, Any]
    text: str
    tool_calls: list[ToolCall]
    stop: StopReason
    usage: Usage = field(default_factory=Usage)


# A neutral message is one of:
#   {"kind": "user", "text": str}
#   {"kind": "assistant", "raw": dict}
#   {"kind": "tool_results", "results": [{"id": str, "text": str, "is_error": bool}]}
NeutralMessage = dict[str, Any]

# Tool description passed to a client: {"name", "description", "input_schema"}.
ToolDefinition = dict[str, Any]


class ModelClient(Protocol):
    def complete(
        self,
        system: str,
        messages: Sequence[NeutralMessage],
        tools: Sequence[ToolDefinition],
        model: ModelRef,
        max_tokens: int,
        session_id: str,
        timeout_s: float,
    ) -> Reply: ...


def _reason_text(exc: BaseException) -> str:
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return str(message)


def _error_markers(exc: BaseException) -> list[str]:
    values: list[Any] = [
        getattr(exc, "type", None),
        getattr(exc, "code", None),
        getattr(exc, "error_code", None),
    ]
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        values.extend([body.get("type"), body.get("code")])
        nested = body.get("error")
        if isinstance(nested, dict):
            values.extend([nested.get("type"), nested.get("code")])
        elif isinstance(nested, str):
            values.append(nested)
    return [value.lower() for value in values if isinstance(value, str)]


def _status_error(status_code: int, exc: BaseException, provider: str) -> ModelError:
    text = f"{provider}: HTTP {status_code}: {_reason_text(exc)}"
    if status_code in _UNAVAILABLE_STATUS or status_code >= 500:
        return ModelUnavailable(
            text, permanent=status_code in (401, 403, 404),
        )
    if status_code == 413:
        return ContextTooLong(text)
    if status_code == 400:
        message = _reason_text(exc).lower()
        if (any(marker in _CONTEXT_MARKERS for marker in _error_markers(exc))
                or "prompt is too long" in message):
            return ContextTooLong(text)
        return ModelRejected(text)
    if 400 <= status_code < 500:
        return ModelRejected(text)
    return ModelUnavailable(text)


def classify_exception(exc: BaseException, provider: str) -> ModelError:
    """Map a provider SDK exception to the harness's error classes."""
    if isinstance(exc, (ModelUnavailable, ModelRejected, ContextTooLong)):
        return exc
    import anthropic
    import openai
    if isinstance(exc, (
        anthropic.APIConnectionError,
        anthropic.APITimeoutError,
        openai.APIConnectionError,
        openai.APITimeoutError,
        httpx2.TransportError,
        TimeoutError,
        ConnectionError,
    )):
        return ModelUnavailable(f"{provider}: {type(exc).__name__}: {_reason_text(exc)}")
    if isinstance(exc, (anthropic.APIStatusError, openai.APIStatusError)):
        return _status_error(exc.status_code, exc, provider)
    if isinstance(exc, (anthropic.APIResponseValidationError, openai.APIResponseValidationError)):
        return ModelUnavailable(
            f"{provider}: invalid response: {type(exc).__name__}: {_reason_text(exc)}"
        )
    if isinstance(exc, (anthropic.APIError, openai.APIError)):
        return ModelUnavailable(f"{provider}: {type(exc).__name__}: {_reason_text(exc)}")
    return ModelUnavailable(f"{provider}: {type(exc).__name__}: {_reason_text(exc)}")


def _anthropic_messages(messages: Sequence[NeutralMessage]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        kind = message.get("kind")
        if kind == "user":
            result.append({"role": "user", "content": _utf8_safe(message["text"])})
        elif kind == "assistant":
            result.append(_utf8_safe(message["raw"]))
        elif kind == "tool_results":
            result.append({
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": item["id"],
                        "content": _utf8_safe(item["text"]),
                        "is_error": bool(item.get("is_error", False)),
                    }
                    for item in message["results"]
                ],
            })
        else:
            raise ValueError(f"unknown neutral message kind: {kind!r}")
    return result


def _openai_messages(messages: Sequence[NeutralMessage]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        kind = message.get("kind")
        if kind == "user":
            result.append({"role": "user", "content": _utf8_safe(message["text"])})
        elif kind == "assistant":
            raw = _utf8_safe(message["raw"])
            if (isinstance(raw, dict) and raw.get("content") is None
                    and not raw.get("tool_calls")
                    and not raw.get("function_call")):
                raw = {**raw, "content": ""}
            result.append(raw)
        elif kind == "tool_results":
            for item in message["results"]:
                result.append({
                    "role": "tool",
                    "tool_call_id": item["id"],
                    "content": _utf8_safe(item["text"]),
                })
        else:
            raise ValueError(f"unknown neutral message kind: {kind!r}")
    return result


def _anthropic_stop(stop_reason: str | None) -> StopReason:
    if stop_reason == "tool_use":
        return "tool_use"
    if stop_reason in ("max_tokens", "model_context_window_exceeded"):
        return "length"
    if stop_reason == "refusal":
        return "refusal"
    return "end"


def _openai_stop(
    finish_reason: str | None, refusal: str | None, has_tool_calls: bool,
) -> StopReason:
    if finish_reason == "length":
        return "length"
    if refusal or finish_reason == "content_filter":
        return "refusal"
    if has_tool_calls or finish_reason in ("tool_calls", "function_call"):
        return "tool_use"
    return "end"


def _retryable_exception(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status in (408, 409, 429) or status >= 500
    import anthropic
    import openai
    return isinstance(exc, (
        anthropic.APIConnectionError,
        anthropic.APITimeoutError,
        openai.APIConnectionError,
        openai.APITimeoutError,
        httpx2.TransportError,
        TimeoutError,
        ConnectionError,
    ))


# A longer wait is a limit: the role moves to its next model instead of sitting still.
_MAX_RETRY_AFTER_S = 60.0


def _sleep_before_retry(deadline: float, attempt: int) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    delay = min(0.5 * (2 ** (attempt - 1)), remaining / 2)
    if delay > 0:
        time.sleep(delay)


def _retry_after_seconds(exc: BaseException) -> float | None:
    """The server's Retry-After / Retry-After-Ms delay in seconds, if any."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    for header, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        raw = headers.get(header)
        if raw is None:
            continue
        try:
            value = float(str(raw).strip()) * scale
        except (TypeError, ValueError):
            continue
        if value != value or value < 0:  # NaN or negative
            continue
        if value == float("inf"):
            return value
        return value
    raw = headers.get("retry-after")
    if raw:
        try:
            parsed = email.utils.parsedate_tz(str(raw))
            if parsed is not None:
                value = email.utils.mktime_tz(parsed) - time.time()
                return max(0.0, value)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _format_delay(delay: float) -> str:
    if delay == float("inf"):
        return "infinite"
    if float(delay).is_integer():
        return str(int(delay))
    return f"{delay:g}"


def _retry_after_error(
    error: Exception,
    provider: str,
    delay: float,
    remaining: float,
    *,
    retries_exhausted: bool,
) -> ModelUnavailable:
    detail = str(error)
    if retries_exhausted:
        reason = f"Retry-After {_format_delay(delay)}s but retries are exhausted"
    else:
        reason = (
            f"Retry-After {_format_delay(delay)}s is longer than this call "
            f"may wait ({max(0.0, min(remaining, _MAX_RETRY_AFTER_S)):.2f}s)"
        )
    return ModelUnavailable(
        f"{provider}: {reason}: {detail}",
        permanent=False,
    )


def _call_with_deadline(
    call: Any,
    deadline: float,
    provider: str,
    timeout_s: float,
) -> Any:
    """Run one SDK call in a daemon thread and return by the hard deadline.

    httpx applies its timeout per read/write, so a server that trickles bytes
    can outlive the request timeout. The caller stops waiting at the deadline.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModelUnavailable(
            f"{provider}: request timed out after {timeout_s}s",
            permanent=False,
        )
    results: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            results.put((True, call()))
        except BaseException as exc:  # propagate in the caller's thread
            results.put((False, exc))

    worker = threading.Thread(target=invoke, daemon=True)
    worker.start()
    try:
        ok, value = results.get(timeout=remaining)
    except queue.Empty:
        raise ModelUnavailable(
            f"{provider}: request timed out after {timeout_s}s",
            permanent=False,
        ) from None
    if ok:
        return value
    raise value


class AnthropicClient:
    """Anthropic Messages client using streaming with adaptive thinking."""

    def __init__(
        self,
        api_key: str | None,
        *,
        auth_token: str | None = None,
        base_url: str | None = None,
        max_retries: int = 2,
        http_client: httpx2.Client | None = None,
    ) -> None:
        self._max_retries = max(0, int(max_retries))
        kwargs: dict[str, Any] = {"max_retries": 0}
        if api_key is not None:
            kwargs["api_key"] = api_key
        if auth_token is not None:
            kwargs["auth_token"] = auth_token
        if base_url is not None:
            kwargs["base_url"] = base_url
        if http_client is not None:
            kwargs["http_client"] = http_client
        import anthropic
        self._client = anthropic.Anthropic(**kwargs)

    def complete(
        self,
        system: str,
        messages: Sequence[NeutralMessage],
        tools: Sequence[ToolDefinition],
        model: ModelRef,
        max_tokens: int,
        session_id: str,
        timeout_s: float,
    ) -> Reply:
        params: dict[str, Any] = {
            "model": model.model,
            "max_tokens": max_tokens,
            "system": _utf8_safe(system),
            "messages": _anthropic_messages(messages),
            "tools": [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool["input_schema"],
                    "eager_input_streaming": True,
                }
                for tool in tools
            ],
            "thinking": {"type": "adaptive"},
            "cache_control": {"type": "ephemeral"},
        }
        if model.effort:
            params["output_config"] = {"effort": model.effort}

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        message: Any = None
        value_attempts = 0
        network_attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelUnavailable(
                    f"{model.provider}: request timed out after {timeout_s}s",
                    permanent=False,
                )

            def invoke(remaining: float = remaining) -> Any:
                with self._client.messages.stream(
                    **params, timeout=remaining,
                ) as stream:
                    return stream.get_final_message()

            try:
                message = _call_with_deadline(
                    invoke, deadline, model.provider, timeout_s,
                )
                break
            except ValueError as exc:
                value_attempts += 1
                if value_attempts >= 3:
                    raise ModelRejected(
                        f"{model.provider}: unparseable tool arguments in stream"
                    ) from exc
            except Exception as exc:
                error = classify_exception(exc, model.provider)
                network_attempts += 1
                retryable = _retryable_exception(exc)
                retry_after = _retry_after_seconds(exc) if retryable else None
                if retry_after is not None:
                    now_remaining = deadline - time.monotonic()
                    fits = 0 <= retry_after < min(now_remaining, _MAX_RETRY_AFTER_S)
                    if (fits
                            and network_attempts <= self._max_retries):
                        if retry_after > 0:
                            time.sleep(retry_after)
                        continue
                    raise _retry_after_error(
                        error, model.provider, retry_after, now_remaining,
                        retries_exhausted=fits,
                    ) from exc
                if retryable and network_attempts <= self._max_retries:
                    _sleep_before_retry(deadline, network_attempts)
                    continue
                if error is exc:
                    raise
                raise error from exc
        assert message is not None

        raw = {
            "role": "assistant",
            "content": [
                block.model_dump(mode="json", exclude_none=True)
                for block in message.content
            ],
        }
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in message.content:
            if block.type == "text":
                if block.text:
                    texts.append(block.text)
            elif block.type == "tool_use":
                arguments = block.input if isinstance(block.input, dict) else {}
                calls.append(ToolCall(
                    id=block.id,
                    name=block.name,
                    arguments=arguments,
                    invalid=not isinstance(block.input, dict),
                ))
        usage_obj = getattr(message, "usage", None)
        cache_read = int(getattr(usage_obj, "cache_read_input_tokens", 0) or 0)
        cache_creation = int(getattr(usage_obj, "cache_creation_input_tokens", 0) or 0)
        base_input = int(getattr(usage_obj, "input_tokens", 0) or 0)
        usage = Usage(
            input_tokens=base_input + cache_read + cache_creation,
            output_tokens=int(getattr(usage_obj, "output_tokens", 0) or 0),
            cache_read_tokens=cache_read,
        )
        return Reply(
            raw=raw,
            text="\n".join(texts),
            tool_calls=calls,
            stop=_anthropic_stop(message.stop_reason),
            usage=usage,
        )


class OpenAICompatibleClient:
    """OpenAI-compatible chat completions client (non-streaming)."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        session_header: str | None = None,
        max_retries: int = 2,
        supports_reasoning_effort: bool = False,
        http_client: httpx2.Client | None = None,
    ) -> None:
        self._session_header = session_header
        self._supports_reasoning_effort = bool(supports_reasoning_effort)
        self._max_retries = max(0, int(max_retries))
        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "max_retries": 0,
            "default_headers": {"User-Agent": USER_AGENT},
        }
        if base_url is not None:
            kwargs["base_url"] = base_url
        if http_client is not None:
            kwargs["http_client"] = http_client
        import openai
        self._client = openai.OpenAI(**kwargs)

    def complete(
        self,
        system: str,
        messages: Sequence[NeutralMessage],
        tools: Sequence[ToolDefinition],
        model: ModelRef,
        max_tokens: int,
        session_id: str,
        timeout_s: float,
    ) -> Reply:
        openai_messages: list[dict[str, Any]] = [
            {"role": "system", "content": _utf8_safe(system)},
        ]
        openai_messages.extend(_openai_messages(messages))
        tool_params = _utf8_safe([
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool["input_schema"],
                },
            }
            for tool in tools
        ])
        extra_headers: dict[str, str] | None = None
        if self._session_header:
            extra_headers = {self._session_header: session_id}
        request: dict[str, Any] = {
            "model": model.model,
            "messages": openai_messages,
            "tools": tool_params,
            "max_tokens": max_tokens,
            "extra_headers": extra_headers,
        }
        if model.effort and self._supports_reasoning_effort:
            request["reasoning_effort"] = model.effort
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelUnavailable(
                    f"{model.provider}: request timed out after {timeout_s}s",
                    permanent=False,
                )

            def invoke(remaining: float = remaining) -> Any:
                return self._client.chat.completions.create(
                    **request, timeout=remaining,
                )

            try:
                completion = _call_with_deadline(
                    invoke, deadline, model.provider, timeout_s,
                )
                break
            except Exception as exc:
                error = classify_exception(exc, model.provider)
                attempts += 1
                retryable = _retryable_exception(exc)
                retry_after = _retry_after_seconds(exc) if retryable else None
                if retry_after is not None:
                    now_remaining = deadline - time.monotonic()
                    fits = 0 <= retry_after < min(now_remaining, _MAX_RETRY_AFTER_S)
                    if (fits
                            and attempts <= self._max_retries):
                        if retry_after > 0:
                            time.sleep(retry_after)
                        continue
                    raise _retry_after_error(
                        error, model.provider, retry_after, now_remaining,
                        retries_exhausted=fits,
                    ) from exc
                if retryable and attempts <= self._max_retries:
                    _sleep_before_retry(deadline, attempts)
                    continue
                if error is exc:
                    raise
                raise error from exc

        if not completion.choices:
            raise ModelRejected(f"{model.provider}: response contained no choices")
        choice = completion.choices[0]
        message = choice.message
        raw = message.model_dump(mode="json", exclude_none=True)
        calls: list[ToolCall] = []
        for call in message.tool_calls or []:
            function = getattr(call, "function", None)
            name = getattr(function, "name", "") if function is not None else ""
            raw_args = getattr(function, "arguments", None) if function is not None else None
            arguments: dict[str, Any] = {}
            invalid = True
            if isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args)
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, dict):
                    arguments = parsed
                    invalid = False
            calls.append(ToolCall(
                id=getattr(call, "id", ""),
                name=name,
                arguments=arguments,
                invalid=invalid,
            ))

        usage_obj = completion.usage
        cached = 0
        if usage_obj is not None and usage_obj.prompt_tokens_details is not None:
            cached = int(usage_obj.prompt_tokens_details.cached_tokens or 0)
        usage = Usage(
            input_tokens=int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage_obj, "completion_tokens", 0) or 0),
            cache_read_tokens=cached,
        )
        return Reply(
            raw=raw,
            text=message.content or "",
            tool_calls=calls,
            stop=_openai_stop(choice.finish_reason, message.refusal, bool(calls)),
            usage=usage,
        )


