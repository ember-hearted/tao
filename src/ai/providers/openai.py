"""OpenAI Chat Completions 请求与流式响应。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import cast

from ..images import resize_image
from ..message import (
    AssistantMessage,
    ImageContent,
    Message,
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
from ..tool import ToolDeclaration
from ._shared import (
    _MISSING_TOOL_RESULT,
    HTTPStream,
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
    _tool_calls,
    _untrusted,
)
from ._shared import (
    DEFAULT_MAX_RETRIES as DEFAULT_MAX_RETRIES,
)
from ._shared import (
    PayloadHook as PayloadHook,
)
from ._shared import (
    ResponseHook as ResponseHook,
)
from .config import (
    ModelInfo,
    ProviderError,
    merge_extra_body,
)

# 上游的结束原因 -> 我们的结束原因. 表里没有的一律当正常停.
_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "toolUse",
}


class OpenAIChatStream(HTTPStream):
    # 每个实例绑定一个模型。思考模式不同, 端点接受的工具选项也可能不同。
    _automatic_only: frozenset[str | None] = frozenset()

    def _request(self, request: StreamRequest, payload: dict[str, object]) -> Iterator[StreamChunk]:
        if request.tool_choice != "required" or payload.get("tool_choice") != "required":
            yield from super()._request(request, payload)
            return
        if request.thinking_level not in self._automatic_only:
            chunks = super()._request(request, payload)
            try:
                first = next(chunks, None)
            except ProviderError as error:
                # 仅在首包前明确拒绝该参数时降级一次, 不能重放已输出的片段。
                if (
                    error.status not in (400, 422)
                    or "tool_choice" not in (error.body or "").lower()
                ):
                    raise
            else:
                if first is not None:
                    yield first
                    yield from chunks
                return
        automatic = dict(payload)
        del automatic["tool_choice"]
        for chunk in super()._request(request, automatic):
            if isinstance(chunk, StreamDone):
                self._automatic_only |= {request.thinking_level}
            yield chunk

    @staticmethod
    def _endpoint(base: str) -> str:
        return f"{base}/chat/completions"

    def _payload(self, request: StreamRequest) -> dict[str, object]:
        return _payload(request, self._model)

    def _parse_sse(self, lines: Iterable[bytes], api_key: str) -> Iterator[StreamChunk]:
        return _parse_sse(lines, self._model, api_key)

    def _headers(self, api_key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers


def _payload(request: StreamRequest, model: ModelInfo) -> dict[str, object]:
    prompt, tools = _replay(request)
    messages: list[dict[str, object]] = []
    if prompt and any(isinstance(m, UserMessage) for m in request.messages):
        prompt = with_input_rule(prompt)
    if prompt:
        messages.append(
            {
                "role": _instruction_role(model),
                "content": prompt,
            },
        )
    images: list[dict[str, object]] = []
    for message in request.messages:
        if isinstance(message, ToolResultMessage):
            # 同一批 tool 消息必须连续紧跟 assistant.tool_calls; 带图片结果的
            # user 消息先攒着, 等这串 tool 消息发完再补.
            items = _encode_message(message, model)
            messages.append(items[0])
            images.extend(items[1:])
            continue
        if images:
            messages.extend(images)
            images.clear()
        messages.extend(_encode_message(message, model))
    messages.extend(images)
    messages = _close_tool_calls(messages)
    payload: dict[str, object] = {
        "model": model.id,
        "stream": True,
        "messages": messages,
    }
    if model.compat.stream_usage:
        payload["stream_options"] = {"include_usage": True}
    if model.compat.prompt_cache_key and request.session_id:
        payload["prompt_cache_key"] = request.session_id
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.max_tokens is not None:
        field = "max_completion_tokens" if model.compat.max_completion_tokens else "max_tokens"
        payload[field] = request.max_tokens
    level = request.thinking_level
    if level is not None and model.reasoning_efforts is not None:
        if level not in model.reasoning_efforts:
            raise ProviderError(f"模型 {model.id} 没有思考档位 {level}")
        effort = model.reasoning_efforts[level]
        field = model.compat.reasoning_effort_field
        if effort is not None and field is not None:
            payload[field] = effort
    if tools and model.tools:
        payload["tools"] = [_tool(declaration) for declaration in tools]
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
    return merge_extra_body(payload, model.extra_body)


def _close_tool_calls(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """给没有结果的 tool_call 补一条占位 tool 消息。

    兼容 OpenAI 的端点要求 assistant.tool_calls 后紧跟每个调用的 tool 消息。
    进程在工具执行中途退出会留下只有调用的历史, 补齐后请求才能发出去。
    """
    out: list[dict[str, object]] = []
    index = 0
    while index < len(messages):
        item = messages[index]
        index += 1
        out.append(item)
        if item.get("role") != "assistant" or not item.get("tool_calls"):
            continue
        calls = _call_ids(item["tool_calls"])
        answered: set[str] = set()
        while index < len(messages) and messages[index].get("role") == "tool":
            current = messages[index]
            index += 1
            out.append(current)
            answered.add(str(current.get("tool_call_id") or ""))
        for call_id in calls:
            if call_id not in answered:
                out.append(
                    {"role": "tool", "tool_call_id": call_id, "content": _MISSING_TOOL_RESULT}
                )
    return out


def _call_ids(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for item in cast("list[dict[str, object]]", raw):
        ids.append(str(item.get("id") or ""))
    return ids


def _instruction_role(model: ModelInfo) -> str:
    return "developer" if model.compat.developer_role else "system"


def _encode_message(
    message: Message,
    model: ModelInfo,
) -> list[dict[str, object]]:
    if isinstance(message, SystemMessage):
        return []
    if isinstance(message, UserMessage):
        return [
            {
                "role": "user",
                "content": _user_content(message.content, model),
            }
        ]
    if isinstance(message, AssistantMessage):
        return _assistant_message(message, model)
    return _tool_result_message(message, model)


def _user_content(
    content: str | list[TextContent | ImageContent],
    model: ModelInfo,
) -> object:
    if isinstance(content, str):
        return _untrusted(content)
    if not model.supports_image:
        text = "\n".join(
            block.text if isinstance(block, TextContent) else "(image omitted: vision unsupported)"
            for block in content
        )
        return _untrusted(text)
    parts: list[dict[str, object]] = []
    for block in content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "text", "text": _untrusted(block.text)})
        else:
            # 图片在这里按模型限制压一遍; 纯函数幂等, 已合规的图原样编码, 不重采样.
            image = resize_image(block, _resize_options(model))
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{image.mime_type};base64,{image.data}",
                    },
                }
            )
    return parts


def _assistant_message(
    message: AssistantMessage,
    model: ModelInfo,
) -> list[dict[str, object]]:
    texts: list[str] = []
    thinking: list[str] = []
    calls: list[ToolCall] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                texts.append(block.text)
        elif isinstance(block, ThinkingContent):
            if block.thinking and not block.redacted:
                thinking.append(block.thinking)
        else:
            calls.append(block)
    field = model.compat.reasoning_field
    parts = texts if field is not None else thinking + texts
    content = "\n\n".join(parts) if parts else None
    reasoning = "\n".join(thinking) if thinking and field is not None else None
    if content is None and not calls and reasoning is None:
        return []
    item: dict[str, object] = {"role": "assistant", "content": content}
    if reasoning is not None and field is not None:
        item[field] = reasoning
    if calls:
        item["tool_calls"] = [_tool_call(call) for call in calls]
    return [item]


def _tool_call(call: ToolCall) -> dict[str, object]:
    return {
        "id": call.id,
        "type": "function",
        "function": {
            "name": call.name,
            "arguments": json.dumps(call.arguments, ensure_ascii=False),
        },
    }


def _tool_result_message(
    message: ToolResultMessage,
    model: ModelInfo,
) -> list[dict[str, object]]:
    texts: list[str] = []
    images: list[ImageContent] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                texts.append(block.text)
        else:
            images.append(block)
    text = "\n".join(texts)
    if not text and images:
        text = "(see attached image)" if model.supports_image else "(no tool output)"
    items: list[dict[str, object]] = [
        {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": text,
        }
    ]
    if not images:
        return items
    if model.supports_image:
        parts: list[dict[str, object]] = [
            {"type": "text", "text": "Attached image(s) from tool result:"}
        ]
        for image in images:
            resized = resize_image(image, _resize_options(model))
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{resized.mime_type};base64,{resized.data}",
                    },
                }
            )
        items.append({"role": "user", "content": parts})
    else:
        items[0]["content"] = f"{text}\n(image omitted: vision unsupported)"
    return items


def _tool(declaration: ToolDeclaration) -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": declaration.name,
            "description": declaration.description,
            "parameters": _schema(declaration),
        },
    }


def _parse_sse(lines: Iterable[bytes], model: ModelInfo, api_key: str) -> Iterator[StreamChunk]:
    """把 SSE 行流翻译成我们的片段. 工具调用参数与思考增量都在这里拼完整."""
    body_filter = _CredentialFilter(api_key)
    thought_filter = _CredentialFilter(api_key)
    content_parts: list[str] = []
    thinking_parts: list[str] = []
    calls: dict[int, _PendingCall] = {}
    finish_reason: str | None = None
    stop_reason: StopReason = "stop"
    usage = Usage(input=0, output=0)
    for raw in lines:
        line = raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if data == "[DONE]":
            break
        chunk = _event(data, api_key)
        usage = _usage(chunk, usage, model)
        choices = _as_list(chunk.get("choices"))
        if not choices:
            continue
        choice = _as_dict(choices[0])
        finish = choice.get("finish_reason")
        if isinstance(finish, str):
            finish_reason = finish
            stop_reason = _FINISH_REASONS.get(finish, "stop")
        delta = _as_dict(choice.get("delta") or {})
        thinking = _reasoning_delta(delta, model)
        text = delta.get("content")
        if thinking and (thinking := thought_filter.feed(thinking)):
            thinking_parts.append(thinking)
            yield ThinkingDelta(text=thinking)
        if isinstance(text, str) and (text := body_filter.feed(text)):
            content_parts.append(text)
            yield TextDelta(text=text)
        for slot in _merge_tool_calls(delta.get("tool_calls"), calls):
            yield from slot.progress(api_key)
    else:
        if calls or not finish_reason:
            raise _failure("TRANSPORT", "模型响应完成前连接已断开")
    if calls and finish_reason not in (None, "tool_calls", "stop"):
        raise _failure("PROTOCOL", "工具调用生成未正常结束")
    if thought_filter.pending:
        thinking_parts.append(thought_filter.pending)
        yield ThinkingDelta(text=thought_filter.pending)
    if body_filter.pending:
        content_parts.append(body_filter.pending)
        yield TextDelta(text=body_filter.pending)
    tools = _tool_calls(calls)
    if not (content_parts or thinking_parts or tools):
        if finish_reason not in (None, "stop"):
            raise _failure("REQUEST", "模型提前结束且没有返回内容")
        raise _failure("EMPTY_RESPONSE", "模型返回了空响应")
    _check_tools(tools, api_key)
    for slot in calls.values():
        yield from slot.progress(api_key, final=True)
    yield StreamDone(
        content="".join(content_parts),
        tool_calls=tools,
        stop_reason=stop_reason,
        usage=usage,
        thinking="".join(thinking_parts),
    )


def _reasoning_delta(delta: dict[str, object], model: ModelInfo) -> str | None:
    """按兼容开关读出这一步的思考增量. 字段为 None 或值为空时不解析."""
    field = model.compat.reasoning_delta_field
    if field is None:
        return None
    value = delta.get(field)
    if isinstance(value, str) and value:
        return value
    return None


def _merge_tool_calls(value: object, calls: dict[int, _PendingCall]) -> Iterator[_PendingCall]:
    for raw_call in _as_list(value):
        call = _as_dict(raw_call)
        index = call.get("index", 0)
        if type(index) is not int or index < 0:
            raise _failure("PROTOCOL", "工具调用序号无效")
        if index not in calls:
            calls[index] = _PendingCall(index)
        slot = calls[index]
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id:
            slot.id = call_id
        function = _as_dict(call.get("function") or {})
        name = function.get("name")
        if isinstance(name, str) and name:
            slot.name += name
        arguments = function.get("arguments")
        if arguments is not None and not isinstance(arguments, str):
            raise _failure("PROTOCOL", "工具参数分片不是字符串")
        if arguments:
            slot.parts.append(arguments)
            slot.size += len(arguments.encode("utf-8"))
        yield slot


def _usage(chunk: dict[str, object], current: Usage, model: ModelInfo) -> Usage:
    raw = chunk.get("usage")
    if not isinstance(raw, dict):
        return current
    usage = cast("dict[str, object]", raw)
    prompt = _as_int(usage.get("prompt_tokens"))
    if prompt is None:
        return current
    completion = _as_int(usage.get("completion_tokens"))
    reported_total = _as_int(usage.get("total_tokens")) or 0
    # 部分兼容接口会在真正用量之后再送一块全零 usage, 不能覆盖已读到的计数.
    if prompt <= 0 and (completion or 0) <= 0 and reported_total <= 0:
        return current
    details = usage.get("prompt_tokens_details")
    cached = None
    cache_write = 0
    if isinstance(details, dict):
        detail = cast("dict[str, object]", details)
        cached = _as_int(detail.get("cached_tokens"))
        cache_write = _as_int(detail.get("cache_write_tokens")) or 0
    cache_read = cached
    if cache_read is None:
        cache_read = _as_int(usage.get("prompt_cache_hit_tokens"))
    if cache_read is None:
        cache_read = _as_int(usage.get("cached_tokens"))
    if cache_read is None:
        cache_read = 0
    completion_details = usage.get("completion_tokens_details")
    reasoning = None
    if isinstance(completion_details, dict):
        detail = cast("dict[str, object]", completion_details)
        reasoning = _as_int(detail.get("reasoning_tokens"))
    if reasoning is None:
        reasoning = _as_int(usage.get("reasoning_tokens"))
    output = completion if completion is not None else 0
    input_tokens = max(0, prompt - cache_read - cache_write)
    total = input_tokens + output + cache_read + cache_write
    return Usage(
        input=input_tokens,
        output=output,
        cache_read=cache_read,
        cache_write=cache_write,
        total_tokens=total,
        cost_total=_cost(model, input_tokens, output, cache_read + cache_write),
        reasoning=reasoning if reasoning is not None else current.reasoning,
    )


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _failure("PROTOCOL", "模型响应字段不是数组")
    return cast("list[object]", value)
