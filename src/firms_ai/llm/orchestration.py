"""Bounded, provider-independent execution of registered FIRMS tools."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from time import monotonic

from ..schemas import ErrorStatus, ToolErrorResult
from .client import ConversationItem, ModelClient, ProviderError, ToolCall, ToolOutput, ToolSpec, UserMessage

_PROMPT_PATH = Path(__file__).with_name("system_prompt.md")


class OrchestrationError(RuntimeError):
    """A response could not be produced within the request limits."""


@dataclass(frozen=True)
class Limits:
    max_rounds: int = 4
    max_tool_calls: int = 4
    max_input_tokens: int = 50_000
    max_output_tokens: int = 2_000
    max_context_chars: int = 250_000
    max_tool_output_chars: int = 64_000
    timeout_seconds: float = 30

    def __post_init__(self) -> None:
        for field in (
            "max_rounds", "max_tool_calls", "max_input_tokens", "max_output_tokens",
            "max_context_chars", "max_tool_output_chars",
        ):
            value = getattr(self, field)
            if type(value) is not int or value < 1:
                raise ValueError(f"{field} received {value!r}, expected a positive integer")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds received {self.timeout_seconds!r}, expected a positive duration")


@dataclass(frozen=True)
class Tool[Arguments]:
    """A registered tool with an argument parser and a timeout-aware executor."""

    spec: ToolSpec
    parse: Callable[[dict[str, object]], Arguments]
    execute: Callable[[Arguments, float], dict[str, object]]


@dataclass(frozen=True)
class ChatResult:
    text: str
    history: tuple[ConversationItem, ...]
    input_tokens: int
    output_tokens: int
    tool_calls: int


class Orchestrator:
    def __init__(
        self,
        client: ModelClient,
        tools: Sequence[Tool],
        *,
        instructions: str | None = None,
        limits: Limits = Limits(),
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._client = client
        self._tools = {tool.spec.name: tool for tool in tools}
        if len(self._tools) != len(tools) or "" in self._tools:
            raise ValueError("Tool registry requires unique, non-empty tool names")
        self._specs = tuple(tool.spec for tool in tools)
        self._instructions = _PROMPT_PATH.read_text(encoding="utf-8") if instructions is None else instructions
        self._limits = limits
        self._clock = clock

    def run(self, question: str, *, history: tuple[ConversationItem, ...] = ()) -> ChatResult:
        """Answer one user turn. Reuse only application-owned history from previous runs."""
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Question requires a non-empty string")
        deadline = self._clock() + self._limits.timeout_seconds
        conversation = [*history, UserMessage(question)]
        seen_arguments: set[tuple[str, str]] = set()
        used_call_ids = {item.call_id for item in history if isinstance(item, ToolOutput)}
        input_tokens = output_tokens = tool_calls = 0

        for round_number in range(self._limits.max_rounds):
            tokens_left = self._limits.max_output_tokens - output_tokens
            if tokens_left <= 0:
                raise OrchestrationError("The response reached its output token limit")
            context_chars = len(self._instructions) + sum(_context_chars(item) for item in conversation)
            if context_chars > self._limits.max_context_chars:
                raise OrchestrationError("The conversation exceeded its context size limit")
            specs = self._specs if tool_calls < self._limits.max_tool_calls else ()
            try:
                turn = self._client.respond(
                    self._instructions, tuple(conversation), specs, tokens_left, self._remaining(deadline)
                )
            except ProviderError as error:
                raise OrchestrationError(str(error)) from error
            self._remaining(deadline)

            input_tokens += turn.input_tokens
            output_tokens += turn.output_tokens
            if input_tokens > self._limits.max_input_tokens:
                raise OrchestrationError("The request exceeded its cumulative input token limit")
            if output_tokens > self._limits.max_output_tokens:
                raise OrchestrationError("The response exceeded its output token limit")
            conversation.append(turn)
            if not turn.calls:
                if not turn.text.strip():
                    raise OrchestrationError("The model returned an empty answer")
                return ChatResult(turn.text, tuple(conversation), input_tokens, output_tokens, tool_calls)

            if round_number + 1 == self._limits.max_rounds:
                raise OrchestrationError("The model requested tools on its final response round")
            if not specs:
                raise OrchestrationError("The model requested tools after exhausting the call budget")
            if output_tokens >= self._limits.max_output_tokens:
                raise OrchestrationError("No output tokens remain for an answer after the tool request")

            call_ids = {call.call_id for call in turn.calls}
            if "" in call_ids or call_ids & used_call_ids or len(call_ids) != len(turn.calls):
                raise OrchestrationError("The model returned missing or repeated tool call identifiers")
            used_call_ids.update(call_ids)
            for call in turn.calls:
                if tool_calls >= self._limits.max_tool_calls:
                    output = _error("execution_failure", "Tool call limit reached.")
                else:
                    tool_calls += 1
                    output = self._execute(call, seen_arguments, deadline)
                conversation.append(ToolOutput(call.call_id, output))

        raise AssertionError("Orchestration loop must return or raise")

    def _execute(self, call: ToolCall, seen: set[tuple[str, str]], deadline: float) -> str:
        tool = self._tools.get(call.name)
        if tool is None:
            return _error("invalid_request", "The requested tool is not registered.")
        try:
            arguments = json.loads(call.arguments, object_pairs_hook=_unique_arguments)
            if not isinstance(arguments, dict):
                raise ValueError
            canonical = _json(arguments)
            parsed = tool.parse(arguments)
        except (TypeError, ValueError, RecursionError):
            return _error("invalid_request", "Supply valid arguments for the registered tool.")
        key = (call.name, canonical)
        if key in seen:
            return _error("invalid_request", "This tool call already ran during this request.")
        seen.add(key)

        remaining = self._remaining(deadline)
        try:
            result = tool.execute(parsed, remaining)
            if not isinstance(result, dict):
                raise TypeError
            output = _json(result)
        except Exception:
            output = _error("execution_failure", "The FIRMS tool could not complete this request.")
        self._remaining(deadline)
        if len(output) > self._limits.max_tool_output_chars:
            return _error("execution_failure", "Tool output exceeded its size limit.")
        return output

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise OrchestrationError("The request exceeded its time limit")
        return remaining


def _context_chars(item: ConversationItem) -> int:
    if isinstance(item, UserMessage):
        return len(item.text)
    if isinstance(item, ToolOutput):
        return len(item.call_id) + len(item.output)
    if item.provider_items:
        return len(_json(item.provider_items))
    return len(item.text) + sum(len(call.arguments) + len(call.name) + len(call.call_id) for call in item.calls)


def _json(value: object) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _unique_arguments(pairs: list[tuple[str, object]]) -> dict[str, object]:
    arguments = dict(pairs)
    if len(arguments) != len(pairs):
        raise ValueError("Tool arguments require unique JSON object keys")
    return arguments


def _error(status: ErrorStatus, message: str) -> str:
    return _json(ToolErrorResult(status, message).to_dict())
