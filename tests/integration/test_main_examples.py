"""Exercise the example launcher and Maritaca adapter without credentials or network."""

import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from firms_ai.llm.client import MaritacaClient, ToolCall, ToolOutput, ToolSpec, UserMessage


class TestExamples(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(main, "_install_missing_extensions"))

    def test_data_check_does_not_access_model_credentials(self):
        with (
            patch.object(main, "_maritaca_key", side_effect=AssertionError("credential access")),
            patch.object(main, "_check_data", return_value=0) as check,
        ):
            self.assertEqual(main.main(check_data=True), 0)
        check.assert_called_once()

    def test_interactive_mode_keeps_history_for_follow_up_questions(self):
        history = (UserMessage("First question"),)
        runner = Mock()
        runner.run.side_effect = [
            SimpleNamespace(text="Could you clarify?", history=history),
            SimpleNamespace(text="Thanks for clarifying.", history=()),
        ]
        with (
            patch.object(main, "_maritaca_key", return_value="fixture-token"),
            patch.object(main, "os", SimpleNamespace(environ={})),
            patch.object(main, "MaritacaClient"),
            patch.object(main, "_example_boundaries"),
            patch.object(main, "Orchestrator", return_value=runner),
            patch("builtins.input", side_effect=["First question", " ", "A clarification", EOFError]),
            redirect_stdout(StringIO()) as stdout,
        ):
            status = main.main(interactive=True)

        self.assertEqual(status, 0)
        self.assertEqual(
            [entry.args for entry in runner.run.call_args_list],
            [("First question",), ("A clarification",)],
        )
        self.assertEqual(
            [entry.kwargs["history"] for entry in runner.run.call_args_list],
            [(), history],
        )
        self.assertIn("Thanks for clarifying.", stdout.getvalue())

    @unittest.skipUnless(main.ADMIN_FILE.is_file(), "local South America Admin-1 file is absent")
    def test_runs_three_independent_prompts_using_local_boundaries(self):
        with TemporaryDirectory() as directory:
            dotenv = Path(directory) / ".env"
            dotenv.write_text("export MARITACA_API='fixture-token' # comment\n", encoding="utf-8")
            runner = Mock()
            runner.run.return_value.text = "Mock response"
            with (
                patch.object(main, "ROOT", Path(directory)),
                patch.object(main, "os", SimpleNamespace(environ={})),
                patch.object(main, "MaritacaClient") as client,
                patch.object(main, "Orchestrator", return_value=runner) as orchestrator,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                status = main.main()

        self.assertEqual(status, 0)
        client.assert_called_once_with("fixture-token", "sabia-4")
        self.assertEqual(tuple(call.args[0] for call in runner.run.call_args_list), main.EXAMPLES)
        self.assertEqual(stdout.getvalue().count("Mock response"), 3)
        self.assertNotIn("fixture-token", stdout.getvalue() + stderr.getvalue())
        self.assertEqual(orchestrator.call_args.args[1][0].spec.name, "daily_occurrences")


class TestMaritacaClient(unittest.TestCase):
    def test_translates_chat_completions_calls_and_replays_outputs(self):
        message = {
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {
                "name": "daily_occurrences", "arguments": "{}",
            }}],
        }
        transport = Mock(side_effect=[
            {"choices": [{"finish_reason": "tool_calls", "message": message}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            {"choices": [{"finish_reason": "stop", "message": {"content": "Done"}}]},
        ])
        client = MaritacaClient("fixture-token", "fixture-model", transport=transport)
        user = UserMessage("Question")
        tool = ToolSpec("daily_occurrences", "Query FIRMS", {"type": "object"})

        first = client.respond("Prompt", (user,), (tool,), 30, 5)
        second = client.respond(
            "Prompt", (user, first, ToolOutput("call_1", "{}")), (tool,), 25, 5
        )

        self.assertEqual(first.calls, (ToolCall("call_1", "daily_occurrences", "{}"),))
        self.assertEqual((first.input_tokens, first.output_tokens), (10, 5))
        self.assertEqual(second.text, "Done")
        request = transport.call_args.args[0]
        self.assertEqual(request["messages"][-1], {"role": "tool", "tool_call_id": "call_1", "content": "{}"})
        self.assertEqual(request["tools"][0]["function"]["name"], tool.name)
