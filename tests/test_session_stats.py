"""会话统计里的上下文占用。收尾改写和空用量不能把读数清成 0。"""

from pathlib import Path

from agent.entry import Event
from agent.projection import AdapterDefaults, RequestHeader
from agent.session import SessionStore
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


def record_header(
    session: SessionStore, window: int | None, *, adapter: AdapterDefaults | None = None
) -> None:
    header = RequestHeader(
        provider="faux",
        model="faux-1",
        tools=(),
        reason="initial",
        context_window=window,
        adapter=adapter,
    )
    session.append_event(
        Event(
            type="request/header", payload=header.to_dict(), at="", id="", seq=None, parent_id=None
        )
    )


def test_worker_context_uses_latest_conversation_input(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "worker.jsonl", cwd=str(tmp_path))
    record_header(session, 100)
    session.append_message(assistant(Usage(input=90)))
    session.append_message(UserMessage(content="继续", timestamp=2))
    session.append_message(assistant(Usage(input=20, cache_read=20, cache_write=11, output=7)))
    session.append_message(assistant(Usage(input=3)))
    session.append_message(UserMessage(content="再问", timestamp=3))
    session.append_message(assistant(Usage()))
    assert SessionStore(session.path, cwd=str(tmp_path)).context_usage() == (51, 100)


def test_worker_context_requires_positive_window(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "worker.jsonl", cwd=str(tmp_path))
    session.append_message(assistant(Usage(total_tokens=61, output=11)))
    assert session.context_usage() is None
    record_header(session, 0)
    assert session.context_usage() is None
    record_header(session, None)
    assert session.context_usage() is None
    adapter = AdapterDefaults(
        protocol="faux", context_window=100, max_output=20, tools=True, vision=False
    )
    record_header(session, None, adapter=adapter)
    assert session.context_usage() == (50, 100)


def test_worker_context_invalidated_by_context_changes(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "worker.jsonl", cwd=str(tmp_path))
    record_header(session, 100)
    user = session.append_message(UserMessage(content="问", timestamp=1))
    session.append_message(assistant(Usage(input=80)))
    session.append_compaction("摘要", user.id, tokens_before=80)
    assert session.context_usage() is None
    session.append_compaction("摘要", user.id, tokens_before=80, tokens_after=15)
    assert session.context_usage() == (15, 100)
    session.append_context_edit(user.id, None)
    assert session.context_usage() is None
    session.append_message(UserMessage(content="新问题", timestamp=2))
    session.append_message(assistant(Usage(input=75)))
    assert session.context_usage() == (75, 100)
    session.append_model_change("faux", "faux-2")
    assert session.context_usage() is None
