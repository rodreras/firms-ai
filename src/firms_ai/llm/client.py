"""Provider interface and OpenAI Responses adapter."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic, sleep
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

_OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
_MARITACA_CHAT_URL = "https://chat.maritaca.ai/api/chat/completions"
_MAX_RESPONSE_BYTES = 2_000_000
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class ProviderError(RuntimeError):
    """A model request failed or returned an unusable response."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, object]


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class UserMessage:
    text: str


@dataclass(frozen=True)
class ToolOutput:
    call_id: str
    output: str


@dataclass(frozen=True)
class ModelTurn:
    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    # OpenAI reasoning and call items must be replayed alongside tool outputs.
    provider_items: tuple[dict, ...] = field(default=(), repr=False, compare=False)


type ConversationItem = UserMessage | ModelTurn | ToolOutput
type Transport = Callable[[dict[str, object], float], object]


class ModelClient(Protocol):
    def respond(
        self,
        instructions: str,
        history: tuple[ConversationItem, ...],
        tools: tuple[ToolSpec, ...],
        max_output_tokens: int,
        timeout: float,
    ) -> ModelTurn: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HTTPClient:
    _endpoint: str
    _provider: str

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        max_attempts: int = 2,
        transport: Transport | None = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError(f"{self._provider} API key is missing. Expected a non-empty credential")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"{self._provider} model received {model!r}, expected a non-empty model identifier")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError(f"max_attempts received {max_attempts!r}, expected a positive integer")
        self._api_key = api_key
        self._model = model
        self._max_attempts = max_attempts
        self._transport = transport if transport is not None else self._post

    def _send(
        self, payload: dict[str, object], timeout: float, parse: Callable[[object], ModelTurn]
    ) -> ModelTurn:
        deadline = monotonic() + timeout
        for attempt in range(self._max_attempts):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ProviderError(f"{self._provider} request exceeded its time limit")
            try:
                response = self._transport(payload, remaining)
                if monotonic() >= deadline:
                    raise ProviderError(f"{self._provider} request exceeded its time limit")
                return parse(response)
            except HTTPError as error:
                message = f"{self._provider} request returned HTTP {error.code}"
                error.close()
                if error.code not in _RETRYABLE_STATUS:
                    raise ProviderError(message) from None
            except (URLError, TimeoutError) as error:
                message = f"{self._provider} request failed with {type(error).__name__}"
            delay = min(2.0, 0.25 * (attempt + 1))
            if attempt + 1 == self._max_attempts or monotonic() + delay >= deadline:
                raise ProviderError(message)
            sleep(delay)

        raise AssertionError("Provider retry loop must return or raise")

    def _post(self, payload: dict[str, object], timeout: float) -> object:
        request = Request(
            self._endpoint,
            data=json.dumps(payload, allow_nan=False).encode(),
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
        )
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ProviderError(f"{self._provider} response exceeded {_MAX_RESPONSE_BYTES} bytes")
        try:
            return json.loads(body)
        except (UnicodeError, ValueError):
            raise ProviderError(f"{self._provider} returned an invalid JSON body") from None


class OpenAIClient(_HTTPClient):
    """Use the Responses API with caller-supplied credentials and model."""

    _endpoint = _OPENAI_RESPONSES_URL
    _provider = "OpenAI"

    def respond(
        self,
        instructions: str,
        history: tuple[ConversationItem, ...],
        tools: tuple[ToolSpec, ...],
        max_output_tokens: int,
        timeout: float,
    ) -> ModelTurn:
        payload = {
            "model": self._model,
            "instructions": instructions,
            "input": _openai_history(history),
            "tools": [
                {"type": "function", "name": tool.name, "description": tool.description,
                 "parameters": tool.parameters, "strict": False}
                for tool in tools
            ],
            "max_output_tokens": max_output_tokens,
            "store": False,
            "include": ["reasoning.encrypted_content"],
        }
        return self._send(payload, timeout, _parse_response)


class MaritacaClient(_HTTPClient):
    """Use Maritaca's Chat Completions API with the shared HTTP transport."""

    _endpoint = _MARITACA_CHAT_URL
    _provider = "Maritaca"

    def respond(
        self,
        instructions: str,
        history: tuple[ConversationItem, ...],
        tools: tuple[ToolSpec, ...],
        max_output_tokens: int,
        timeout: float,
    ) -> ModelTurn:
        messages: list[dict[str, object]] = [{"role": "system", "content": instructions}]
        for item in history:
            if isinstance(item, UserMessage):
                messages.append({"role": "user", "content": item.text})
            elif isinstance(item, ToolOutput):
                messages.append({"role": "tool", "tool_call_id": item.call_id, "content": item.output})
            else:
                message: dict[str, object] = {"role": "assistant", "content": item.text or None}
                if item.calls:
                    message["tool_calls"] = [
                        {"id": call.call_id, "type": "function", "function": {
                            "name": call.name, "arguments": call.arguments,
                        }}
                        for call in item.calls
                    ]
                messages.append(message)

        payload: dict[str, object] = {
            "model": self._model, "messages": messages, "max_tokens": max_output_tokens,
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": {
                    "name": tool.name, "description": tool.description, "parameters": tool.parameters,
                }}
                for tool in tools
            ]
        return self._send(payload, timeout, _parse_maritaca_response)


def _parse_maritaca_response(response: object) -> ModelTurn:
    try:
        choice = response["choices"][0]
        if choice["finish_reason"] not in ("stop", "tool_calls"):
            raise ValueError
        message = choice["message"]
        text = message.get("content")
        calls = tuple(
            ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"])
            for call in message.get("tool_calls") or ()
        )
        usage = response.get("usage") or {}
        input_tokens, output_tokens = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        if (
            (text is not None and not isinstance(text, str))
            or any(type(value) is not int or value < 0 for value in (input_tokens, output_tokens))
            or not all(
                isinstance(value, str)
                for call in calls for value in (call.call_id, call.name, call.arguments)
            )
        ):
            raise ValueError
        return ModelTurn(text or "", calls, input_tokens, output_tokens)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ProviderError("Maritaca returned an incomplete or malformed response") from None


def _openai_history(history: tuple[ConversationItem, ...]) -> list[dict]:
    items = []
    for item in history:
        if isinstance(item, UserMessage):
            items.append({"role": "user", "content": item.text})
        elif isinstance(item, ToolOutput):
            items.append({"type": "function_call_output", "call_id": item.call_id, "output": item.output})
        elif item.provider_items:
            items.extend(item.provider_items)
        else:
            if item.text:
                items.append({"role": "assistant", "content": item.text})
            items.extend(
                {"type": "function_call", "call_id": call.call_id, "name": call.name,
                 "arguments": call.arguments}
                for call in item.calls
            )
    return items


def _parse_response(response: object) -> ModelTurn:
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise ProviderError("OpenAI did not return a completed response")
    try:
        output = response["output"]
        if not isinstance(output, list):
            raise ValueError
        text = []
        calls = []
        for item in output:
            if item["type"] == "function_call":
                call = ToolCall(item["call_id"], item["name"], item["arguments"])
                if not all(isinstance(value, str) for value in (call.call_id, call.name, call.arguments)):
                    raise ValueError
                calls.append(call)
            elif item["type"] == "message":
                for part in item["content"]:
                    if part["type"] == "output_text":
                        text.append(part["text"])
                    elif part["type"] == "refusal":
                        text.append(part["refusal"])
        usage = response.get("usage") or {}
        input_tokens, output_tokens = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        if any(type(value) is not int or value < 0 for value in (input_tokens, output_tokens)):
            raise ValueError
        return ModelTurn("\n".join(text), tuple(calls), input_tokens, output_tokens, tuple(output))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ProviderError("OpenAI returned malformed response content") from None
