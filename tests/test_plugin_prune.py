"""插件层测试: 工具结果裁剪."""

from __future__ import annotations

import unittest
from collections.abc import Callable

from agent.loop import TransformContextHook
from agent.plugins import prune_tool_results
from ai.message import Message, TextContent, ToolResultMessage


class NoAbort:
    @property
    def aborted(self) -> bool:
        return False

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def tool_result(text: str, is_error: bool = False) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id="call-1",
        tool_name="read",
        content=[TextContent(text=text)],
        is_error=is_error,
        timestamp=1,
    )


class PruneToolResultsTest(unittest.TestCase):
    def test_old_success_results_are_pruned(self) -> None:
        messages: list[Message] = [
            tool_result("a" * 3000),
            tool_result("b" * 3000),
            tool_result("recent " * 10),
            tool_result("newest " * 10),
        ]
        hook = prune_tool_results(context_window=1000, keep_recent=2, max_chars=100)
        outcome = hook(messages, NoAbort())
        self.assertEqual(len(outcome), len(messages))
        first = outcome[0]
        assert isinstance(first, ToolResultMessage)
        self.assertEqual(len(first.content), 1)
        block = first.content[0]
        assert isinstance(block, TextContent)
        self.assertIn("旧工具结果已裁剪", block.text)
        self.assertIn("3000", block.text)
        self.assertTrue(block.text.startswith("a" * 100))
        self.assertIs(outcome[-1], messages[-1])

    def test_recent_results_and_errors_are_kept(self) -> None:
        messages: list[Message] = [
            tool_result("failed " * 500, is_error=True),
            tool_result("old " * 3000),
            tool_result("fresh"),
        ]
        hook = prune_tool_results(context_window=1000, keep_recent=1, max_chars=10)
        outcome = hook(messages, NoAbort())
        self.assertIs(outcome[0], messages[0])
        self.assertIs(outcome[2], messages[2])

    def test_only_prune_at_three_quarters_of_known_window(self) -> None:
        messages: list[Message] = [tool_result("x" * 3000)]
        for window in (None, 0, 1001):
            hook = prune_tool_results(context_window=window, keep_recent=0)
            self.assertIs(hook(messages, NoAbort())[0], messages[0])
        hook = prune_tool_results(context_window=1000, keep_recent=0)
        result = hook(messages, NoAbort())[0]
        assert isinstance(result, ToolResultMessage)
        block = result.content[0]
        assert isinstance(block, TextContent)
        self.assertTrue(block.text.startswith("x" * 500 + "\n[旧工具结果已裁剪"))

    def test_long_error_preserves_both_ends_under_pressure(self) -> None:
        error = tool_result("start" + "x" * 9000 + "end", is_error=True)
        result = prune_tool_results(context_window=2000)([error], NoAbort())[0]
        assert isinstance(result, ToolResultMessage)
        self.assertTrue(result.is_error)
        block = result.content[0]
        assert isinstance(block, TextContent)
        self.assertLessEqual(len(block.text), 8000)
        self.assertTrue(block.text.startswith("start"))
        self.assertTrue(block.text.endswith("end"))
        self.assertIn("9008", block.text)

    def test_input_messages_are_not_mutated(self) -> None:
        original = tool_result("x" * 3000)
        hook = prune_tool_results(context_window=1000, keep_recent=0, max_chars=10)
        outcome = hook([original], NoAbort())
        self.assertIsNot(outcome[0], original)
        self.assertIs(original.content[0], original.content[0])
        block = original.content[0]
        assert isinstance(block, TextContent)
        self.assertEqual(len(block.text), 3000)


class HookShapeTest(unittest.TestCase):
    def test_factory_matches_transform_context_shape(self) -> None:
        prune: TransformContextHook = prune_tool_results()
        self.assertTrue(callable(prune))


if __name__ == "__main__":
    unittest.main()
