"""工具结果裁剪插件。

旧的成功工具结果占着上下文, 但模型已经不再需要全文。这个插件保留最近若干条
工具结果原样, 更早的、超过字符预算的折成一行占位。错误结果永远不裁, 因为错误
信息往往还要被引用。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from ai.message import Message, TextContent, ToolResultMessage
from ai.tool import AbortHandle

# 钩子形状与循环的 transform_context 一致: 可以同步, 循环会统一收口.
type PruneToolResultsHook = Callable[[list[Message], AbortHandle], list[Message]]


def prune_tool_results(*, keep_recent: int = 3, max_chars: int = 2000) -> PruneToolResultsHook:
    """保留最近 keep_recent 条工具结果; 更早且超过 max_chars 的成功结果折成占位."""

    def hook(messages: list[Message], abort: AbortHandle) -> list[Message]:
        del abort
        seen = 0
        outcome: list[Message] = []
        for message in reversed(messages):
            if isinstance(message, ToolResultMessage) and not message.is_error:
                seen += 1
                if seen > keep_recent:
                    chars = _content_chars(message)
                    if chars > max_chars:
                        outcome.append(
                            replace(
                                message,
                                content=[TextContent(text=f"[旧工具结果已裁剪: 原 {chars} 字符]")],
                            )
                        )
                        continue
            outcome.append(message)
        outcome.reverse()
        return outcome

    return hook


def _content_chars(message: ToolResultMessage) -> int:
    chars = 0
    for block in message.content:
        if isinstance(block, TextContent):
            chars += len(block.text)
    return chars


__all__ = ("PruneToolResultsHook", "prune_tool_results")
