"""IM 服务, 文件适配器与工具测试."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import cast

import pytest

from agent.agent import ManualAbort
from ai.message import JsonValue, TextContent
from ai.tool import ToolContext, ToolResult
from runtime.im import (
    FileImAdapter,
    ImError,
    ImHistoryTool,
    ImInbound,
    ImMessage,
    ImReadTool,
    ImReplyTool,
    ImSendTool,
    ImService,
)


def test_ingest_persists_binds_and_calls_handler(tmp_path: Path) -> None:
    service = ImService(tmp_path / "im")
    seen: list[tuple[str, str, str]] = []

    async def handler(chat: str, message: ImMessage, session_path: str) -> None:
        seen.append((chat, message.text, session_path))

    async def scenario() -> None:
        service.set_inbound_handler(handler)
        message = await service.ingest(ImInbound(chat="team", text="你好", sender="alice"))
        assert message.id == "team#1"
        assert service.binding("team") is not None
        assert service.binding("team") == seen[0][2]
        assert service.history("team")[0].text == "你好"
        assert service.read("team#1").sender == "alice"

    asyncio.run(scenario())
    assert seen and seen[0][0] == "team"
    reloaded = ImService(tmp_path / "im")
    assert reloaded.history("team")[0].text == "你好"
    assert reloaded.binding("team") == seen[0][2]


def test_send_records_outbound_and_uses_file_adapter(tmp_path: Path) -> None:
    root = tmp_path / "im"
    service = ImService(root)
    adapter = FileImAdapter(root)
    service.register_adapter(adapter, default=True)

    async def scenario() -> None:
        receipt = await service.send("team", "公开回复")
        assert receipt.status == "confirmed"
        messages = service.history("team")
        assert messages[-1].text == "公开回复"
        assert messages[-1].direction == "out"
        reply = await service.send("team", "引用回复", reply_to="team#1")
        assert reply.status == "confirmed"

    asyncio.run(scenario())
    lines = [
        json.loads(line)
        for line in (root / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [line["text"] for line in lines] == ["公开回复", "引用回复"]
    assert lines[1]["reply_to"] == "team#1"


def test_send_without_adapter_or_empty_text_rejected(tmp_path: Path) -> None:
    service = ImService(tmp_path / "im")
    with pytest.raises(ImError):
        asyncio.run(service.send("team", "x"))
    service.register_adapter(FileImAdapter(tmp_path / "im"), default=True)
    with pytest.raises(ImError):
        asyncio.run(service.send("team", "   "))


def test_file_adapter_polls_inbox_once_and_persists_offset(tmp_path: Path) -> None:
    root = tmp_path / "im"
    root.mkdir()
    adapter = FileImAdapter(root, poll_interval=0.02)
    received: list[ImInbound] = []

    async def receive(inbound: ImInbound) -> None:
        received.append(inbound)

    async def scenario() -> None:
        await adapter.start(receive)
        line = json.dumps({"chat": "team", "sender": "bob", "text": "到货"}, ensure_ascii=False)
        with (root / "inbox.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        for _ in range(50):
            if received:
                break
            await asyncio.sleep(0.02)
        await adapter.stop()

    asyncio.run(scenario())
    assert [(item.chat, item.text, item.sender) for item in received] == [("team", "到货", "bob")]
    assert (root / "inbox.offset").read_text(encoding="utf-8").strip() != ""
    # 重启后从保存的偏移继续, 不重复投递.
    restarted = FileImAdapter(root, poll_interval=0.02)
    again: list[ImInbound] = []

    async def receive_again(inbound: ImInbound) -> None:
        again.append(inbound)

    async def scenario2() -> None:
        await restarted.start(receive_again)
        await asyncio.sleep(0.08)
        await restarted.stop()

    asyncio.run(scenario2())
    assert again == []


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(cwd=str(tmp_path), signal=ManualAbort())


def _payload(result: ToolResult) -> dict[str, JsonValue]:
    block = result.content[0]
    assert isinstance(block, TextContent)
    parsed: object = json.loads(block.text)
    assert isinstance(parsed, dict)
    return cast(dict[str, JsonValue], parsed)


def _objects(value: JsonValue) -> list[dict[str, JsonValue]]:
    assert isinstance(value, list)
    items: list[dict[str, JsonValue]] = []
    for item in value:
        assert isinstance(item, dict)
        items.append(cast(dict[str, JsonValue], item))
    return items


def _object(value: JsonValue) -> dict[str, JsonValue]:
    assert isinstance(value, dict)
    return cast(dict[str, JsonValue], value)


def test_im_tools_history_read_send_reply(tmp_path: Path) -> None:
    root = tmp_path / "im"
    service = ImService(root)
    service.register_adapter(FileImAdapter(root), default=True)
    context = _context(tmp_path)
    asyncio.run(service.ingest(ImInbound(chat="team", text="原消息", sender="alice")))
    history = asyncio.run(ImHistoryTool(service).execute("c1", {"chat": "team"}, context))
    messages = _objects(_payload(history)["messages"])
    assert messages[0]["text"] == "原消息"
    read = asyncio.run(ImReadTool(service).execute("c2", {"chat": "team", "id": "team#1"}, context))
    assert _object(_payload(read)["message"])["sender"] == "alice"
    sent = asyncio.run(
        ImSendTool(service).execute("c3", {"chat": "team", "text": "新消息"}, context)
    )
    assert _object(_payload(sent)["receipt"])["status"] == "confirmed"
    replied = asyncio.run(
        ImReplyTool(service).execute(
            "c4", {"chat": "team", "message_id": "team#1", "text": "回复"}, context
        )
    )
    assert _object(_payload(replied)["receipt"])["status"] == "confirmed"
    messages = service.history("team")
    assert [message.text for message in messages] == ["原消息", "新消息", "回复"]
    assert messages[-1].reply_to == "team#1"
