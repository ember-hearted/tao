"""会话统计里的上下文占用。收尾改写和空用量不能把读数清成 0。"""

from ai.message import AssistantMessage, TextContent, ToolResultMessage, Usage, UserMessage
from app.web.stats import session_stats


def assistant(usage: Usage, *, text: str = "答") -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)],
        provider="faux",
        model="faux-1",
        usage=usage,
        stop_reason="stop",
        timestamp=1,
    )


def test_context_tokens_keep_the_last_conversation_call() -> None:
    stats = session_stats(
        [
            UserMessage(content="问", timestamp=1),
            assistant(Usage(input=800, cache_read=200, output=20, total_tokens=1020)),
        ],
        context_window=10_000,
    )
    assert stats["context_tokens"] == 1000
    assert stats["context_window"] == 10_000


def test_empty_usage_does_not_clear_context_tokens() -> None:
    stats = session_stats(
        [
            UserMessage(content="问", timestamp=1),
            assistant(Usage(input=1200, output=10, total_tokens=1210)),
            UserMessage(content="再问", timestamp=2),
            assistant(Usage()),
        ]
    )
    assert stats["context_tokens"] == 1200
    assert stats["steps"] == 2


def test_rewrite_reply_does_not_replace_conversation_context() -> None:
    stats = session_stats(
        [
            UserMessage(content="问", timestamp=1),
            assistant(Usage(input=8000, output=40, total_tokens=8040), text="原稿"),
            assistant(Usage(input=120, output=20, total_tokens=140), text="改写"),
        ],
        context_window=1_000_000,
    )
    assert stats["context_tokens"] == 8000
    assert stats["steps"] == 2
    assert stats["input"] == 8120


def test_tool_round_still_uses_the_latest_conversation_call() -> None:
    stats = session_stats(
        [
            UserMessage(content="问", timestamp=1),
            assistant(Usage(input=3000, output=5, total_tokens=3005), text=""),
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="ok")],
                is_error=False,
                timestamp=2,
            ),
            assistant(Usage(input=3200, output=8, total_tokens=3208)),
        ]
    )
    assert stats["context_tokens"] == 3200
