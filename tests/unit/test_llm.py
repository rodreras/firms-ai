import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from firms_ai.llm.client import (
    ModelTurn,
    OpenAIClient,
    ProviderError,
    ToolCall,
    ToolOutput,
    ToolSpec,
    UserMessage,
)
from firms_ai.llm.orchestration import Limits, OrchestrationError, Orchestrator, Tool
from firms_ai.schemas import DailyOccurrencesRequest

ARGS = {
    "geography": "Amazonas", "start": "2025-08-12", "end": "2025-08-12",
    "product": "VIIRS_NOAA20_SP",
}
SPEC = ToolSpec("daily_occurrences", "Query daily FIRMS aggregates.", DailyOccurrencesRequest.json_schema())


class TestOpenAIClient(unittest.TestCase):
    def setUp(self):
        self.transport = Mock()
        self.client = OpenAIClient("example-token", "test-model", transport=self.transport)

    def test_translates_tool_calls_and_results(self):
        raw_call = {"type": "function_call", "call_id": "c1", "name": SPEC.name, "arguments": "{}"}
        self.transport.side_effect = [
            {"status": "completed", "output": [raw_call], "usage": {"output_tokens": 5}},
            {"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "Result"}]}
            ]},
        ]
        first = self.client.respond("prompt", (UserMessage("Question"),), (SPEC,), 42, 5)
        self.assertEqual(first.calls, (ToolCall("c1", SPEC.name, "{}"),))
        self.assertEqual(first.output_tokens, 5)
        second = self.client.respond(
            "prompt", (UserMessage("Question"), first, ToolOutput("c1", '{"status":"empty"}')),
            (SPEC,), 37, 5,
        )
        self.assertEqual(second.text, "Result")
        request = self.transport.call_args.args[0]
        self.assertEqual(request["model"], "test-model")
        self.assertEqual(request["max_output_tokens"], 37)
        self.assertFalse(request["store"])
        self.assertFalse(request["tools"][0]["strict"])
        self.assertEqual(request["input"][1], raw_call)
        self.assertEqual(request["input"][2]["call_id"], "c1")

    def test_retries_rate_limit_and_does_not_retry_client_error(self):
        rate_limit = HTTPError("https://api.openai.com", 429, "rate limited", {}, BytesIO())
        invalid = HTTPError("https://api.openai.com", 400, "invalid", {}, BytesIO())
        self.transport.side_effect = [rate_limit, invalid]
        with patch("firms_ai.llm.client.sleep") as sleep, self.assertRaisesRegex(ProviderError, "400"):
            self.client.respond("prompt", (UserMessage("Question"),), (), 42, 5)
        self.assertEqual(self.transport.call_count, 2)
        sleep.assert_called_once()

    def test_handles_incomplete_and_malformed_replies(self):
        for response in (
            {"status": "incomplete", "output": []},
            {"status": "completed", "output": [{"type": "function_call"}]},
        ):
            self.transport.return_value = response
            with self.assertRaises(ProviderError):
                self.client.respond("prompt", (UserMessage("Question"),), (), 42, 5)


class TestOrchestrator(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.execute = Mock(return_value={"status": "empty"})
        self.tool = Tool(SPEC, DailyOccurrencesRequest.from_dict, self.execute)
        self.runner = Orchestrator(self.client, (self.tool,), instructions="Use FIRMS data.")

    def run_calls(self, *calls):
        self.client.respond.side_effect = [ModelTurn(calls=calls), ModelTurn(text="Final answer")]
        return self.runner.run("Question")

    def test_runs_valid_tool_and_can_reuse_completed_history(self):
        result = self.run_calls(ToolCall("c1", SPEC.name, json.dumps(ARGS)))
        self.assertEqual(result.text, "Final answer")
        request, remaining_time = self.execute.call_args.args
        self.assertEqual(request.geography, "Amazonas")
        self.assertGreater(remaining_time, 0)
        self.assertEqual(result.history[-2], ToolOutput("c1", '{"status":"empty"}'))

        self.client.respond.side_effect = [ModelTurn(text="Follow-up")]
        followup = self.runner.run("And then?", history=result.history)
        self.assertEqual(followup.history[:-2], result.history)
        self.execute.assert_called_once()

    def test_rejects_unknown_malformed_and_duplicate_calls(self):
        result = self.run_calls(
            ToolCall("c1", "unregistered", "{}"),
            ToolCall("c2", SPEC.name, "{"),
            ToolCall("c3", SPEC.name, json.dumps(ARGS)),
            ToolCall("c4", SPEC.name, json.dumps(dict(reversed(list(ARGS.items()))))),
        )
        self.execute.assert_called_once()
        statuses = [
            json.loads(item.output)["status"] for item in result.history if isinstance(item, ToolOutput)
        ]
        self.assertEqual(statuses, ["invalid_request", "invalid_request", "empty", "invalid_request"])

    def test_limits_calls_and_serialized_output(self):
        self.runner = Orchestrator(
            self.client, (self.tool,), instructions="Use FIRMS data.",
            limits=Limits(max_tool_calls=1, max_tool_output_chars=64),
        )
        self.execute.return_value = {"data": "x" * 1000}
        result = self.run_calls(
            ToolCall("c1", SPEC.name, json.dumps(ARGS)),
            ToolCall("c2", SPEC.name, json.dumps(ARGS)),
        )
        self.execute.assert_called_once()
        self.assertEqual(self.client.respond.call_args.args[2], ())
        self.assertTrue(all(
            json.loads(item.output)["status"] == "execution_failure"
            for item in result.history if isinstance(item, ToolOutput)
        ))

    def test_stops_when_no_model_round_remains(self):
        self.runner = Orchestrator(
            self.client, (self.tool,), instructions="Use FIRMS data.", limits=Limits(max_rounds=1)
        )
        self.client.respond.return_value = ModelTurn(calls=(ToolCall("c1", SPEC.name, json.dumps(ARGS)),))
        with self.assertRaisesRegex(OrchestrationError, "round"):
            self.runner.run("Question")
        self.execute.assert_not_called()

    def test_stops_before_tool_execution_when_token_budget_is_exhausted(self):
        for usage, message in (({"input_tokens": 11}, "input token"), ({"output_tokens": 10}, "output tokens")):
            with self.subTest(usage=usage):
                runner = Orchestrator(
                    self.client, (self.tool,), instructions="Use FIRMS data.",
                    limits=Limits(max_input_tokens=10, max_output_tokens=10),
                )
                self.client.respond.return_value = ModelTurn(
                    calls=(ToolCall("c1", SPEC.name, json.dumps(ARGS)),), **usage
                )
                with self.assertRaisesRegex(OrchestrationError, message):
                    runner.run("Question")
        self.execute.assert_not_called()

    def test_stops_when_provider_consumes_deadline(self):
        clock = Mock(side_effect=[0, 0, 31])
        runner = Orchestrator(self.client, (self.tool,), instructions="Use FIRMS data.", clock=clock)
        self.client.respond.return_value = ModelTurn(text="Too late")

        with self.assertRaisesRegex(OrchestrationError, "time limit"):
            runner.run("Question")
        self.execute.assert_not_called()

    def test_default_prompt_distinguishes_missing_geography_from_scope(self):
        runner = Orchestrator(self.client, ())
        self.client.respond.return_value = ModelTurn(text="Answer")

        runner.run("Question")

        instructions = self.client.respond.call_args.args[0]
        self.assertIn("outside South America", instructions)
        self.assertIn("broader supported area", instructions)
