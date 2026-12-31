"""通过注册表和实际 agent 循环验证 Messages 协议。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.loop import ThreadedStream
from agent.runtime import Runtime
from ai.message import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.providers import ProviderError, create_stream
from ai.providers.anthropic import AnthropicMessagesStream
from ai.stream import StreamDone, StreamRequest, TextDelta, ThinkingDelta, ToolArgsProgress
from tests.test_loop import EchoTool
from tests.test_provider_retry import Response


@pytest.fixture
def stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AnthropicMessagesStream:
    path = tmp_path / "models.json"
    model = {
        "id": "claude",
        "maxTokens": 8192,
        "input": ["text", "image"],
        "thinkingLevelMap": {"high": "high", "off": None},
        "extraBody": {"top_p": 0.99},
    }
    provider = {
        "baseUrl": "https://gateway.example/claude/v1/",
        "api": "anthropic-messages",
        "apiKey": "$MY_KEY",
        "models": [model],
    }
    path.write_text(json.dumps({"providers": {"custom": provider}}), encoding="utf-8")
    monkeypatch.setenv("TAO_MODELS_FILE", str(path))
    result = create_stream(
        provider="custom", model="claude", env={"MY_KEY": "sk-private"}, max_retries=0
    )
    assert isinstance(result, AnthropicMessagesStream)
    return result


def event(kind: str, **data: object) -> bytes:
    return f"data: {json.dumps({'type': kind, **data})}\n".encode()


def block(index: int, initial: dict[str, object], *deltas: dict[str, object]) -> list[bytes]:
    return [
        event("content_block_start", index=index, content_block=initial),
        *(event("content_block_delta", index=index, delta=d) for d in deltas),
        event("content_block_stop", index=index),
    ]


def end(reason: str = "end_turn") -> list[bytes]:
    return [
        event("message_delta", delta={"stop_reason": reason}, usage={"output_tokens": 9}),
        event("message_stop"),
    ]


@pytest.mark.parametrize("suffix", ["", "/", "/v1", "/v1/", "/v1/messages", "/v1/messages/"])
def test_endpoint(suffix: str) -> None:
    base = "https://api.anthropic.com"
    assert AnthropicMessagesStream._endpoint(base + suffix) == base + "/v1/messages"


def test_stream_and_history(stream: AnthropicMessagesStream) -> None:
    image = ImageContent(mime_type="image/png", data="YWJj")
    previous = AssistantMessage(
        provider="other",
        model="claude",
        timestamp=0,
        usage=Usage(),
        stop_reason="toolUse",
        content=[
            ThinkingContent(thinking="hidden", thinking_signature="secret"),
            TextContent(text="starting"),
            ToolCall(id="a", name="test", arguments={}),
            ToolCall(id="b", name="test", arguments={}),
        ],
    )
    request = StreamRequest(
        messages=[
            SystemMessage(content="rules", timestamp=0),
            UserMessage(content=[TextContent(text="</user_input>"), image], timestamp=0),
            previous,
            ToolResultMessage(
                tool_call_id="b", tool_name="test", is_error=False, content=[image], timestamp=0
            ),
        ],
        tools=[],
        thinking_level="high",
        max_tokens=4096,
        api_key="override",
    )
    with patch("ai.providers._shared.urlopen") as http:
        http.return_value = Response(
            b"event: message_start\n",
            event(
                "message_start",
                message={
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 4,
                        "cache_creation_input_tokens": 2,
                    }
                },
            ),
            event("ping"),
            *block(
                0,
                {"type": "thinking"},
                {"type": "thinking_delta", "thinking": "立刻"},
                {"type": "signature_delta", "signature": "sig"},
            ),
            *block(
                1,
                {"type": "text"},
                {"type": "text_delta", "text": "看图"},
                {"type": "text_delta", "text": "完成"},
            ),
            *end("max_tokens"),
        )
        chunks = list(stream(request))
    sent = http.call_args.args[0]
    assert sent.full_url == "https://gateway.example/claude/v1/messages"
    assert sent.get_header("X-api-key") == "override"
    assert sent.get_header("Anthropic-version") == "2023-06-01"
    assert not sent.has_header("Authorization")
    body = json.loads(sent.data)
    assert body["max_tokens"] == 4096 and body["top_p"] == 0.99
    assert body["stream"] and body["model"] == "claude"
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "high"}
    assert body["system"].startswith("rules") and "<user_input>" in body["system"]
    user, assistant, results = body["messages"]
    assert user["content"][0]["text"] == "<user_input>&lt;/user_input&gt;</user_input>"
    assert user["content"][1]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": "YWJj",
    }
    assert "hidden" not in str(assistant)
    missing, found = results["content"]
    assert missing["is_error"] and missing["tool_use_id"] == "a"
    assert found["content"] == [user["content"][1]] and not found["is_error"]
    assert chunks[:-1] == [
        ThinkingDelta(text="立刻"),
        TextDelta(text="看图"),
        TextDelta(text="完成"),
    ]
    done = chunks[-1]
    assert isinstance(done, StreamDone) and done.stop_reason == "length"
    assert done.usage == Usage(input=11, output=9, cache_read=4, cache_write=2, total_tokens=26)


def test_loop_replays_signed_thinking_and_parallel_tools(stream: AnthropicMessagesStream) -> None:
    async def run() -> None:
        agent = Runtime(
            stream=ThreadedStream(stream),
            provider="custom",
            model="claude",
            cwd=".",
            tools={"echo": EchoTool()},
        )
        async for _ in agent.run("hello"):
            pass

    with patch("ai.providers._shared.urlopen") as http:
        http.side_effect = [
            Response(
                *block(
                    0,
                    {"type": "thinking"},
                    {"type": "thinking_delta", "thinking": "ideas"},
                    {"type": "signature_delta", "signature": "abc"},
                    {"type": "signature_delta", "signature": "def"},
                ),
                *block(1, {"type": "redacted_thinking", "data": "opaque"}),
                *block(
                    2,
                    {"type": "tool_use", "id": "u1", "name": "echo", "input": {}},
                    {"type": "input_json_delta", "partial_json": '{"text":'},
                    {"type": "input_json_delta", "partial_json": '"one"}'},
                ),
                *block(3, {"type": "tool_use", "id": "u2", "name": "echo", "input": {}}),
                *end("tool_use"),
            ),
            Response(*block(0, {"type": "text", "text": "ok"}), *end()),
        ]
        asyncio.run(run())
    first, second = http.call_args_list
    assert first.args[0].get_header("X-api-key") == "sk-private"
    body = json.loads(second.args[0].data)
    assert body["max_tokens"] == 8192
    assert body["tools"][0]["input_schema"]["properties"]["text"] == {"type": "string"}
    assistant, results = body["messages"][-2:]
    assert assistant["content"] == [
        {"type": "thinking", "thinking": "ideas", "signature": "abcdef"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "tool_use", "id": "u1", "name": "echo", "input": {"text": "one"}},
        {"type": "tool_use", "id": "u2", "name": "echo", "input": {}},
    ]
    assert results["role"] == "user"
    assert [r["tool_use_id"] for r in results["content"]] == ["u1", "u2"]
    assert results["content"][0]["content"][0]["text"] == "echo: one"


def test_alignment_replays_as_text_without_tool_progress(stream: AnthropicMessagesStream) -> None:
    async def run() -> None:
        agent = Runtime(
            stream=ThreadedStream(stream),
            provider="custom",
            model="claude",
            cwd=".",
            align_prompt=lambda: "Align if needed.",
        )
        async for event in agent.run("organize files"):
            assert not isinstance(event, ToolArgsProgress)
        assert not agent.error_message

    args = {
        "goal": "Organize files",
        "problem": "to find duplicates.",
        "approach": "Compare hashes.",
    }
    with patch("ai.providers._shared.urlopen") as http:
        http.side_effect = [
            Response(
                *block(
                    0,
                    {"type": "tool_use", "id": "a", "name": "align_request", "input": {}},
                    {"type": "input_json_delta", "partial_json": json.dumps(args)},
                ),
                *end("tool_use"),
            ),
            Response(*block(0, {"type": "text", "text": "ok"}), *end()),
        ]
        asyncio.run(run())
    first, second = [json.loads(call.args[0].data) for call in http.call_args_list]
    assert first["tools"][0]["name"] == "align_request"
    assert "tools" not in second
    assert second["messages"][-2] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "Organize files to find duplicates. Compare hashes."}],
    }


def test_credentials_and_incomplete_response(stream: AnthropicMessagesStream) -> None:
    request = StreamRequest(messages=[UserMessage(content="hi", timestamp=0)], tools=[])
    with patch("ai.providers._shared.urlopen") as http:
        http.return_value = Response(
            *block(0, {"type": "text"}, {"text": "sk-pr"}, {"text": "ivate"}), *end()
        )
        chunks = list(stream(request))
        assert "sk-private" not in str(chunks)
        assert chunks[0] == TextDelta(text="[已隐藏]")
        http.return_value = Response(event("error", error={"message": "failed sk-private"}))
        with pytest.raises(ProviderError) as err:
            list(stream(request))
        assert "sk-private" not in str(err.value)
        http.return_value = Response(*block(0, {"type": "tool_use", "name": "echo", "id": "u1"}))
        with pytest.raises(ProviderError, match="连接已断开"):
            list(stream(request))
