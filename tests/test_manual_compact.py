import asyncio
from unittest.mock import AsyncMock

import pytest

from tao.agent.loop import Agent
from tao.ai.types import Message, Request, ToolCall
from tao.runtime.store import Store


def conversation(agent):
    for role, content in (
        ("user", "previous"),
        ("assistant", "detail " * 200),
        ("user", "current"),
        ("assistant", "answer"),
    ):
        agent.save(Message(role=role, content=content))


@pytest.mark.parametrize("window", [0, 128000])
async def test_compact_forces_independent_of_window_and_is_repeatable(tmp_path, window):
    path = tmp_path / "history.db"
    provider = AsyncMock()
    a = Agent(provider, Store(path), "one", window=window)
    conversation(a)
    original = a.store.messages("one")
    leaf = a.store.leaf("one")
    report = await a.compact()
    projected = a.store.messages("one")
    assert report == dict(
        changed=True,
        before=Request(messages=tuple(m for _, m in original)).estimate(),
        after=Request(messages=tuple(m for _, m in projected)).estimate(),
    )
    assert report["before"] > report["after"]
    assert projected[1:] == original[-2:]
    assert "previous" in projected[0][1].content
    provider.assert_not_called()
    assert not (await a.compact())["changed"]
    assert [kind for _, kind, _ in a.store.history("one")] == ["message"] * 4 + [
        "summary"
    ]
    a.store.close()
    reopened = Store(path)
    restored = reopened.messages("one")
    assert restored[0][0] == projected[0][0]
    assert restored[0][1].content == projected[0][1].content
    assert restored[1:] == projected[1:]
    reopened.branch("one", leaf)
    assert reopened.messages("one") == original
    reopened.close()


async def test_empty_and_short_history_no_op():
    a = Agent(None, Store(), summarize=AsyncMock())
    assert await a.compact() == dict(changed=False, before=0, after=0)
    a.save(Message(role="user", content="hello"))
    a.save(Message(role="assistant", content="world"))
    result = await a.compact()
    assert not result["changed"] and result["before"] == result["after"]
    a.summarize.assert_not_awaited()


async def test_compact_keeps_tool_exchanges_intact():
    summary = AsyncMock(return_value="Earlier work")
    a = Agent(None, Store(), summarize=summary)
    for turn in ("old", "new"):
        a.save(Message(role="user", content=turn))
        a.save(
            Message(
                role="assistant",
                content="",
                calls=(ToolCall(id=turn, name="read", arguments={}),),
            )
        )
        a.save(
            Message(
                role="toolResult", content="file", tool_call_id=turn, tool_name="read"
            )
        )
        a.save(Message(role="assistant", content="done"))
    history = a.store.messages(a.session)
    assert (await a.compact())["changed"]
    summary.assert_awaited_once_with([m for _, m in history[:4]])
    assert a.store.messages(a.session)[1:] == history[4:]


async def test_busy_cancel_and_failure_leave_history_intact():
    started = asyncio.Event()

    async def slow(old):
        started.set()
        await asyncio.Event().wait()

    a = Agent(None, Store(), summarize=slow)
    conversation(a)
    original = a.store.history(a.session)
    task = asyncio.create_task(a.compact())
    await asyncio.wait_for(started.wait(), 1)
    with pytest.raises(RuntimeError, match="busy"):
        await a.compact()
    with pytest.raises(RuntimeError, match="busy"):
        await a.run("race", AsyncMock())
    with pytest.raises(RuntimeError):
        a.set_session_id("new")
    a.abort()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not a.task
    a.summarize = AsyncMock(side_effect=ValueError("failed"))
    with pytest.raises(ValueError, match="failed"):
        await a.compact()
    assert not a.task
    a.summarize = AsyncMock(return_value="too large" * 500)
    assert not (await a.compact())["changed"]
    assert a.store.history(a.session) == original


async def test_compaction_during_run_rejected():
    a = Agent(None, Store())
    conversation(a)

    async def emit(event, **data):
        if event == "agent_start":
            with pytest.raises(RuntimeError, match="busy"):
                await a.compact()
            raise StopAsyncIteration

    with pytest.raises(StopAsyncIteration):
        await a.run("run", emit)


async def test_reject_stale_summary():
    a = Agent(None, Store())
    conversation(a)

    async def concurrent_writer(old):
        a.save(Message(role="user", content="later"))
        return "summary"

    a.summarize = concurrent_writer
    with pytest.raises(RuntimeError, match="history changed"):
        await a.compact()
    assert a.store.messages(a.session)[-1][1].content == "later"
    assert all(kind == "message" for _, kind, _ in a.store.history(a.session))
