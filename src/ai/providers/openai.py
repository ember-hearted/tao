"""OpenAI chat completions 协议适配器.

一份覆盖所有兼容 OpenAI 的端点. 只做五件事: 地址与鉴权, 消息翻译,
SSE 解析与工具调用参数拼接, 重试, 用量归一. 循环不接触任何供应商字段.

工具调用参数是最容易出岔子的地方. 各家都把 JSON 字符串切成片吐过来,
拼接只能在这里做, 对外只给完整调用一种形态.
"""

from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from email.message import Message as HeadersMessage
from email.utils import parsedate_to_datetime
from html import escape
from http.client import HTTPException, IncompleteRead, InvalidURL
from ssl import SSLCertVerificationError
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..images import resize_image
from ..message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    RunIssue,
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
    ToolArgsProgress,
    with_input_rule,
)
from ..tool import ToolDeclaration
from .config import ImageResizeOptions, ModelInfo, ProviderConfig, ProviderError, merge_extra_body

# 上游的结束原因 -> 我们的结束原因. 表里没有的一律当正常停.
_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "toolUse",
}

DEFAULT_MAX_RETRIES = 3
_MAX_RETRY_DELAY = 60.0
_MISSING_TOOL_RESULT = "(interrupted: no tool result was recorded)"
_TRANSIENT = {"TIMEOUT", "TRANSPORT", "RATE_LIMIT", "SERVER", "EMPTY_RESPONSE"}

PayloadHook = Callable[[dict[str, object], ModelInfo], dict[str, object] | None]
ResponseHook = Callable[[int, Mapping[str, str]], None]


@dataclass(slots=True)
class _Progress:
    started: bool = False


def _failure(code: str, message: str) -> ProviderError:
    return ProviderError(message, issue=RunIssue(phase="failed", code=code, message=message))


class OpenAIChatStream:
    """一个流函数. 构造时固定供应商与模型; 密钥可在构造时给, 也可由每轮请求覆盖."""

    def __init__(
        self,
        *,
        config: ProviderConfig,
        model: ModelInfo,
        api_key: str = "",
        timeout: float = 60.0,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_delay: float = _MAX_RETRY_DELAY,
        on_payload: PayloadHook | None = None,
        on_response: ResponseHook | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._config = config
        self._model = model
        self._api_key = api_key
        self._timeout = timeout
        self._max_retries = max_retries
        self._max_retry_delay = max_retry_delay
        self._on_payload = on_payload
        self._on_response = on_response
        self._sleep = None if sleep is time.sleep else sleep
        self._jitter = jitter
        self._url = f"{config.base_url.rstrip('/')}/chat/completions"

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        payload = _payload(request, self._model)
        if self._on_payload is not None:
            replacement = self._on_payload(payload, self._model)
            if replacement is not None:
                payload = replacement
        payload = merge_extra_body(payload, self._model.extra_body)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        yield from self._request(request, body)

    def _request(self, request: StreamRequest, body: bytes) -> Iterator[StreamChunk]:
        # 密钥优先用请求里的, 没有则退回构造时解析好的值(显式传参、模型配置或环境变量).
        api_key = request.api_key or self._api_key
        attempt = 0
        while not request.cancelled():
            progress = _Progress()
            try:
                http_request = Request(
                    self._url, data=body, headers=self._headers(api_key), method="POST"
                )
                with urlopen(http_request, timeout=self._timeout) as response:
                    self._notify(response.status, _response_headers(response.headers))
                    yield from _parse_sse(response, self._model, api_key, progress)
                return
            except HTTPError as error:
                status = error.code
                headers = _response_headers(error.headers)
                with error:
                    self._notify(status, headers)
                    detail = _error_body(error, api_key)
                failure = ProviderError(
                    f"模型服务返回 HTTP {status}",
                    status=status,
                    body=detail,
                    retry_after=_retry_after(headers),
                )
            except ProviderError as error:
                failure = error
            except (OSError, EOFError, IncompleteRead) as error:
                reason = error.reason if isinstance(error, URLError) else error
                if isinstance(reason, TimeoutError):
                    failure = _failure("TIMEOUT", "模型请求超时")
                elif isinstance(
                    reason, (SSLCertVerificationError, PermissionError, FileNotFoundError)
                ):
                    failure = _failure("CONFIG", "无法验证模型服务或访问被拒绝")
                else:
                    failure = _failure("TRANSPORT", "模型服务连接中断")
            except (InvalidURL, UnicodeEncodeError):
                failure = _failure("CONFIG", "模型服务地址或请求头无效")
            except (ValueError, HTTPException):
                failure = _failure("PROTOCOL", "模型响应格式异常")

            if request.cancelled():
                return
            failure.issue = replace(failure.issue, attempt=attempt, max_retries=self._max_retries)
            if (
                progress.started
                or failure.issue.code not in _TRANSIENT
                or attempt >= self._max_retries
            ):
                raise failure
            delay = _retry_delay(failure.retry_after, attempt, self._jitter)
            if delay > self._max_retry_delay:
                raise ProviderError(
                    f"重试等待 {delay:.1f}s, 超过上限 {self._max_retry_delay:.1f}s",
                    status=failure.status,
                    body=failure.body,
                    retry_after=delay,
                    issue=replace(failure.issue, message="重试等待时间超过上限"),
                )
            attempt += 1
            yield replace(
                failure.issue, phase="retrying", attempt=attempt, delay_ms=round(delay * 1000)
            )
            if request.cancelled():
                return
            if self._sleep is not None:
                self._sleep(delay)
                continue
            while delay > 0:
                interval = min(delay, 0.1)
                time.sleep(interval)
                if request.cancelled():
                    return
                delay -= interval

    def _notify(self, status: int, headers: Mapping[str, str]) -> None:
        if self._on_response is not None:
            self._on_response(status, headers)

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


def _replay(request: StreamRequest) -> tuple[str, list[ToolDeclaration]]:
    """回放全部 system 消息, 得到最终提示文本与工具集.

    complete 消息表示整份提示, 先清空此前正文与段, 只发新提示.
    """
    parts: list[str] = []
    sections: dict[str, str] = {}
    tools: dict[str, ToolDeclaration] = {}
    for declaration in request.tools:
        tools[declaration.name] = declaration
    for message in request.messages:
        if not isinstance(message, SystemMessage):
            continue
        if message.complete:
            parts.clear()
            sections.clear()
        text = _content_text(message.content)
        if text:
            parts.append(text)
        for name, value in (message.sections or {}).items():
            if value is None:
                sections.pop(name, None)
            else:
                sections[name] = value
        for declaration in message.tools_added or []:
            tools[declaration.name] = declaration
        for name in message.tools_removed or []:
            tools.pop(name, None)
    prompt = "\n\n".join(parts + list(sections.values()))
    return prompt, list(tools.values())


def _content_text(content: str | list[TextContent]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content if block.text)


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


def _untrusted(text: str) -> str:
    return f"<user_input>{escape(text, quote=False)}</user_input>"


def _user_content(
    content: str | list[TextContent | ImageContent],
    model: ModelInfo,
) -> object:
    if isinstance(content, str):
        return _untrusted(content)
    parts: list[dict[str, object]] = []
    for block in content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "text", "text": _untrusted(block.text)})
        elif model.supports_image:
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
        else:
            parts.append({"type": "text", "text": "(image omitted: vision unsupported)"})
    return parts


def _resize_options(model: ModelInfo) -> ImageResizeOptions | None:
    """模型声明的 resize 选项; 没有声明时交给 images 补 pi 文档的保守默认值."""
    limits = model.input_limits
    images = None if limits is None else limits.images
    return None if images is None else images.resize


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
    parameters: dict[str, object] = {
        "type": "object",
        "properties": declaration.parameters.properties,
        "required": list(declaration.parameters.required),
        "additionalProperties": declaration.parameters.additional_properties,
    }
    return {
        "type": "function",
        "function": {
            "name": declaration.name,
            "description": declaration.description,
            "parameters": parameters,
        },
    }


class _CredentialFilter:
    """只暂存可能组成密钥的后缀, 避免先把前半段作为增量发给客户端。"""

    def __init__(self, key: str) -> None:
        self.key = key
        self.pending = ""

    def feed(self, delta: str) -> str:
        if not self.key:
            return delta
        text = self.pending + delta
        self.pending = ""
        if self.key in text:
            logging.getLogger("tao.security").warning("已拦截模型输出中的凭据")
            text = text.replace(self.key, "[已隐藏]")
        for size in range(min(len(text), len(self.key) - 1), 0, -1):
            if text.endswith(self.key[:size]):
                self.pending = text[-size:]
                return text[:-size]
        return text


@dataclass(slots=True)
class _PendingCall:
    index: int
    id: str = ""
    name: str = ""
    parts: list[str] = field(default_factory=list[str])
    size: int = 0
    last: ToolArgsProgress | None = None
    next_update: float = 0.0

    def progress(self, api_key: str, *, final: bool = False) -> Iterator[ToolArgsProgress]:
        now = time.monotonic()
        if not final and now < self.next_update:
            return
        name = self.name if final else _CredentialFilter(api_key).feed(self.name)
        update = ToolArgsProgress(index=self.index, name=name, bytes=self.size)
        if update != self.last:
            self.last = update
            self.next_update = now + 0.1
            yield update


def _parse_sse(
    lines: Iterable[bytes], model: ModelInfo, api_key: str, progress: _Progress
) -> Iterator[StreamChunk]:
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
        try:
            parsed: object = json.loads(data)
        except json.JSONDecodeError:
            raise _failure("PROTOCOL", "模型响应不是合法 JSON") from None
        chunk = _as_dict(parsed)
        if chunk.get("error") is not None:
            raise _failure("PROTOCOL", "模型返回流式错误")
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
        # 以收到的原始分片为准, 凭据过滤器可能尚未放行任何增量。
        if (
            thinking
            or text
            or delta.get("tool_calls")
            or delta.get("reasoning_content")
            or delta.get("reasoning")
        ):
            progress.started = True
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
    if api_key and any(api_key in str(call.to_dict()) for call in tools):
        logging.getLogger("tao.security").warning("已拦截工具调用中的凭据")
        raise _failure("PROTOCOL", "工具调用包含受保护的凭据")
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


def _tool_calls(calls: dict[int, _PendingCall]) -> list[ToolCall]:
    result: list[ToolCall] = []
    for index in sorted(calls):
        slot = calls[index]
        name = slot.name
        if not name:
            continue
        arguments, error = _arguments(name, "".join(slot.parts))
        result.append(
            ToolCall(
                id=slot.id or f"call_{index}",
                name=name,
                arguments=arguments,
                arguments_error=error,
            )
        )
    return result


def _arguments(name: str, raw: str) -> tuple[dict[str, JsonValue], str | None]:
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as error:
        return {}, f"工具 {name} 的参数不是合法 JSON: {error.msg}"
    if not isinstance(parsed, dict):
        return {}, f"工具 {name} 的参数不是对象"
    return cast("dict[str, JsonValue]", parsed), None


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


def _cost(
    model: ModelInfo,
    input_tokens: int,
    output_tokens: int,
    cache_tokens: int,
) -> float | None:
    """按 ModelInfo 单价估算美元成本. ModelInfo 无价格时返回 None."""
    if model.price_in == 0 and model.price_out == 0:
        return None
    total_input = input_tokens + cache_tokens
    return total_input / 1_000_000 * model.price_in + output_tokens / 1_000_000 * model.price_out


def _as_int(value: object) -> int | None:
    if isinstance(value, int):
        return value
    return None


def _as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _failure("PROTOCOL", "模型响应字段不是对象")
    return cast("dict[str, object]", value)


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _failure("PROTOCOL", "模型响应字段不是数组")
    return cast("list[object]", value)


def _response_headers(headers: HeadersMessage | None) -> dict[str, str]:
    if headers is None:
        return {}
    return {str(name).lower(): str(value) for name, value in headers.items()}


def _error_body(error: HTTPError, api_key: str) -> str:
    try:
        raw = error.read()
    except (OSError, HTTPException, EOFError):
        return ""
    detail = raw.decode("utf-8", "replace")
    if api_key:
        detail = detail.replace(api_key, "[REDACTED]")
    return detail[:400]


def _retry_delay(
    after: float | None,
    attempt: int,
    jitter: Callable[[], float],
) -> float:
    if after is not None:
        return after
    delay = min(0.5 * 2**attempt, 8.0)
    return delay * (1.0 - 0.25 * jitter())


def _retry_after(headers: Mapping[str, str]) -> float | None:
    milliseconds = _parse_float(headers.get("retry-after-ms"))
    if milliseconds is not None:
        return max(0.0, milliseconds / 1000.0)
    after = headers.get("retry-after")
    if after is not None:
        seconds = _parse_float(after)
        if seconds is not None:
            return max(0.0, seconds)
        try:
            target: datetime | None = parsedate_to_datetime(after)
        except (TypeError, ValueError):
            target = None
        if target is not None:
            delay = target.timestamp() - time.time()
            return max(0.0, delay)
    return None


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None
