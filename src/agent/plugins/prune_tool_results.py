"""上下文接近窗口上限时, 只缩短发给模型的工具结果副本。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from ai.message import Message, TextContent, ToolResultMessage
from ai.tool import AbortHandle

from ..compaction import estimate_tokens

type PruneToolResultsHook = Callable[[list[Message], AbortHandle], list[Message]]

PREVIEW_CHARS = 500
ERROR_CHARS = 8000


def prune_tool_results(
    *,
    context_window: int | Callable[[], int | None] | None = None,
    keep_recent: int = 3,
    max_chars: int = 2000,
) -> PruneToolResultsHook:
    """窗口用到 75% 后, 保留最近的成功结果、旧结果开头和长报错首尾。"""

    def hook(messages: list[Message], abort: AbortHandle) -> list[Message]:
        del abort
        window = context_window() if callable(context_window) else context_window
        if not window or window <= 0 or estimate_tokens(messages) < window * 0.75:
            return messages

        seen = 0
        outcome = messages.copy()
        for index in reversed(range(len(messages))):
            message = messages[index]
            if not isinstance(message, ToolResultMessage):
                continue
            if not message.is_error:
                seen += 1
                if seen <= keep_recent:
                    continue
            text = "".join(b.text for b in message.content if isinstance(b, TextContent))
            chars = len(text)
            if message.is_error:
                if chars <= ERROR_CHARS:
                    continue
                marker = f"\n[Long error truncated: original {chars} characters]\n"
                half = (ERROR_CHARS - len(marker)) // 2
                preview = text[:half] + marker + text[-half:]
            elif chars > max_chars:
                preview = (
                    text[: min(PREVIEW_CHARS, max_chars)]
                    + f"\n[Old tool result truncated: original {chars} characters]"
                )
            else:
                continue
            images = [b for b in message.content if not isinstance(b, TextContent)]
            outcome[index] = replace(message, content=[TextContent(text=preview), *images])
        return outcome

    return hook


__all__ = ("PruneToolResultsHook", "prune_tool_results")
