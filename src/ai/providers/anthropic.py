"""Anthropic Messages 请求与流式响应。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..images import resize_image
from ..message import (
    AssistantContent,
    AssistantMessage,
    ImageContent,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ..stream import (
    StreamChunk,
    StreamDone,
    StreamRequest,
    TextDelta,
    ThinkingDelta,
    with_input_rule,
)
from ._shared import (
    _MISSING_TOOL_RESULT,
    HTTPStream,
    _arguments,
    _as_dict,
    _as_int,
    _check_tools,
    _cost,
    _CredentialFilter,
    _event,
    _failure,
    _PendingCall,
    _replay,
    _resize_options,
    _schema,
    _untrusted,
)
from .config import ModelInfo, ProviderError, merge_extra_body

type Block = dict[str, object]


class AnthropicMessagesStream(HTTPStream):
    @staticmethod
    def _endpoint(base: str) -> str:
        url = urlsplit(base)
        path = url.path.rstrip("/")
        if not path.endswith("/messages"):
            path += "/messages" if path.endswith("/v1") else "/v1/messages"
        return url._replace(path=path).geturl()

    def _headers(self, api_key: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "anthropic-version": "2023-06-01",
        }
        if api_key:
            headers["x-api-key"] = api_key
        return headers

    def _payload(self, request: StreamRequest) -> Block:
        model = self._model
        prompt, tools = _replay(request)
        body: Block = {
            "model": model.id,
            "stream": True,
            "max_tokens": request.max_tokens or model.max_output,
            "messages": _messages(request, model, self._config.id),
        }
        if prompt:
            body["system"] = (
                with_input_rule(prompt)
                if any(isinstance(m, UserMessage) for m in request.messages)
                else prompt
            )
        if tools and model.tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": _schema(t)}
                for t in tools
            ]
        level = request.thinking_level
        if level is not None and model.reasoning_efforts is not None:
            if level not in model.reasoning_efforts:
                raise ProviderError(f"模型 {model.id} 没有思考档位 {level}")
            effort = model.reasoning_efforts[level]
            if effort is not None:
                body["thinking"] = {"type": "adaptive"}
                body["output_config"] = {"effort": effort}
        if request.temperature is not None and "thinking" not in body:
            body["temperature"] = request.temperature
        return merge_extra_body(body, model.extra_body)

    def _parse_sse(self, lines: Iterable[bytes], api_key: str) -> Iterator[StreamChunk]:
        return _parse_sse(lines, self._model, api_key)


def _input(
    content: str | list[TextContent | ImageContent], model: ModelInfo, *, user: bool
) -> list[Block]:
    blocks: list[Block] = []
    for part in [TextContent(text=content)] if isinstance(content, str) else content:
        if isinstance(part, ImageContent) and model.supports_image:
            image = resize_image(part, _resize_options(model))
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image.mime_type,
                        "data": image.data,
                    },
                }
            )
        else:
            text = (
                part.text
                if isinstance(part, TextContent)
                else "(image omitted: vision unsupported)"
            )
            if text:
                blocks.append({"type": "text", "text": _untrusted(text) if user else text})
    return blocks


def _messages(request: StreamRequest, model: ModelInfo, provider: str) -> list[Block]:
    messages: list[Block] = []
    pending: dict[str, Block] = {}
    for message in request.messages:
        if isinstance(message, SystemMessage):
            continue
        if isinstance(message, ToolResultMessage):
            result = pending.pop(message.tool_call_id, None)
            if result is not None:
                result["is_error"] = message.is_error
                result["content"] = _input(message.content, model, user=False) or "(no tool output)"
            continue
        pending.clear()
        if isinstance(message, UserMessage):
            blocks = _input(message.content, model, user=True)
            if blocks:
                messages.append({"role": "user", "content": blocks})
            continue
        blocks = _assistant(message, provider, model.id)
        if not blocks:
            continue
        messages.append({"role": "assistant", "content": blocks})
        # 同一批工具结果放在紧邻的一个 user 消息中。中断的调用保留错误占位。
        for block in blocks:
            if block["type"] == "tool_use":
                call_id = str(block["id"])
                pending[call_id] = {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": _MISSING_TOOL_RESULT,
                    "is_error": True,
                }
        if pending:
            messages.append({"role": "user", "content": list(pending.values())})
    return messages


def _assistant(message: AssistantMessage, provider: str, model: str) -> list[Block]:
    blocks: list[Block] = []
    for part in message.content:
        if isinstance(part, TextContent):
            if part.text.strip():
                blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ToolCall):
            blocks.append(
                {"type": "tool_use", "id": part.id, "name": part.name, "input": part.arguments}
            )
        elif part.thinking_signature and message.provider == provider and message.model == model:
            if part.redacted:
                blocks.append({"type": "redacted_thinking", "data": part.thinking_signature})
            else:
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": part.thinking,
                        "signature": part.thinking_signature,
                    }
                )
    return blocks if any(b["type"] in ("text", "tool_use") for b in blocks) else []


def _usage(counts: dict[str, int], model: ModelInfo) -> Usage:
    prompt = counts.get("input_tokens", 0)
    output = counts.get("output_tokens", 0)
    read = counts.get("cache_read_input_tokens", 0)
    write = counts.get("cache_creation_input_tokens", 0)
    return Usage(
        input=prompt,
        output=output,
        cache_read=read,
        cache_write=write,
        total_tokens=prompt + output + read + write,
        cost_total=_cost(model, prompt, output, read + write),
    )


@dataclass
class _Block:
    index: int
    kind: str
    parts: list[str] = field(default_factory=list[str])
    signature: str = ""
    call: _PendingCall | None = None

    def finish(self, api_key: str) -> AssistantContent | None:
        text = "".join(self.parts)
        if self.call is not None:
            call = self.call
            arguments, error = _arguments(call.name, "".join(call.parts) or "{}")
            tool = ToolCall(id=call.id, name=call.name, arguments=arguments, arguments_error=error)
            _check_tools([tool], api_key)
            return tool
        if self.kind in ("thinking", "redacted_thinking"):
            if api_key and (api_key in self.signature or api_key in text):
                raise _failure("PROTOCOL", "思考块包含受保护的凭据")
            return ThinkingContent(
                thinking=text,
                thinking_signature=self.signature or None,
                redacted=self.kind == "redacted_thinking",
            )
        if self.kind == "text" and text:
            return TextContent(text=text.replace(api_key, "[已隐藏]") if api_key else text)
        return None


def _parse_sse(lines: Iterable[bytes], model: ModelInfo, api_key: str) -> Iterator[StreamChunk]:
    body_filter = _CredentialFilter(api_key)
    thought_filter = _CredentialFilter(api_key)
    counts: dict[str, int] = {}
    content: list[AssistantContent] = []
    calls: list[ToolCall] = []
    active: _Block | None = None
    reason = ""
    for raw in lines:
        line = raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        event = _event(line[5:].strip(), api_key)
        kind = event.get("type")
        if kind == "message_stop":
            break
        if kind in ("message_start", "message_delta"):
            source = _as_dict(event.get("message")) if kind == "message_start" else event
            for name, value in _as_dict(source.get("usage") or {}).items():
                if (count := _as_int(value)) is not None:
                    counts[name] = count
            if kind == "message_delta":
                reason = str(_as_dict(event.get("delta")).get("stop_reason") or reason)
            continue
        if kind not in ("content_block_start", "content_block_delta", "content_block_stop"):
            continue
        index = _as_int(event.get("index"))
        if index is None:
            raise _failure("PROTOCOL", "模型响应缺少内容块编号")
        if kind == "content_block_start":
            if active is not None:
                raise _failure("PROTOCOL", "上一内容块未结束")
            data = _as_dict(event.get("content_block"))
            active = _Block(index, str(data.get("type")))
            if active.kind == "tool_use":
                name, call_id = data.get("name"), data.get("id")
                if (
                    not isinstance(name, str)
                    or not name
                    or not isinstance(call_id, str)
                    or not call_id
                ):
                    raise _failure("PROTOCOL", "工具调用缺少名称或 ID")
                active.call = _PendingCall(index=len(calls), id=call_id, name=name)
                if data.get("input"):
                    active.call.parts.append(json.dumps(data["input"]))
                yield from active.call.progress(api_key)
            if active.kind == "redacted_thinking":
                active.signature = str(data.get("data") or "")
        elif active is None or active.index != index:
            raise _failure("PROTOCOL", "模型响应内容块顺序异常")
        elif kind == "content_block_stop":
            block = active.finish(api_key)
            if block is not None:
                content.append(block)
                if isinstance(block, ToolCall):
                    calls.append(block)
                    if active.call:
                        yield from active.call.progress(api_key, final=True)
            active = None
            continue
        else:
            data = _as_dict(event.get("delta"))
        # 过滤器会跨块暂存可能的密钥前缀。签名回放按原始块分界, 单独检查凭据。
        if active.kind == "text" and isinstance(text := data.get("text"), str):
            active.parts.append(text)
            if visible := body_filter.feed(text):
                yield TextDelta(text=visible)
        elif active.kind == "thinking":
            if isinstance(thought := data.get("thinking"), str):
                active.parts.append(thought)
                if visible := thought_filter.feed(thought):
                    yield ThinkingDelta(text=visible)
            if isinstance(signature := data.get("signature"), str):
                active.signature += signature
        elif active.call and isinstance(fragment := data.get("partial_json"), str):
            active.call.parts.append(fragment)
            active.call.size += len(fragment.encode())
            yield from active.call.progress(api_key)
    else:
        raise _failure("TRANSPORT", "模型响应完成前连接已断开")
    if active or not reason or bool(calls) != (reason == "tool_use"):
        raise _failure("PROTOCOL", "模型响应或工具调用未正常结束")
    if not content:
        raise _failure("EMPTY_RESPONSE", "模型返回了空响应")
    body = "".join(b.text for b in content if isinstance(b, TextContent))
    thinking = "".join(b.thinking for b in content if isinstance(b, ThinkingContent))
    if api_key and (api_key in body or api_key in thinking):
        raise _failure("PROTOCOL", "跨内容块输出包含受保护的凭据")
    if body_filter.pending:
        yield TextDelta(text=body_filter.pending)
    if thought_filter.pending:
        yield ThinkingDelta(text=thought_filter.pending)
    stop: StopReason = "stop"
    if calls:
        stop = "toolUse"
    elif reason in ("max_tokens", "model_context_window_exceeded"):
        stop = "length"
    yield StreamDone(
        content=body,
        thinking=thinking,
        tool_calls=calls,
        stop_reason=stop,
        usage=_usage(counts, model),
        content_blocks=tuple(content),
    )
