"""流式 HTTP 适配器共用的请求、重试、历史回放与增量处理。"""

from __future__ import annotations

import json
import logging
import random
import time
from abc import ABC, abstractmethod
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

from ..message import (
    JsonValue,
    RunIssue,
    SystemMessage,
    TextContent,
    ToolCall,
)
from ..stream import (
    StreamChunk,
    StreamRequest,
    ToolArgsProgress,
)
from ..tool import ToolDeclaration
from .config import (
    ImageResizeOptions,
    ModelInfo,
    ProviderConfig,
    ProviderError,
    _error_detail,
    merge_extra_body,
)

DEFAULT_MAX_RETRIES = 3
_MAX_RETRY_DELAY = 60.0
_MISSING_TOOL_RESULT = "(interrupted: no tool result was recorded)"
_TRANSIENT = {"TIMEOUT", "TRANSPORT", "RATE_LIMIT", "SERVER", "EMPTY_RESPONSE"}

PayloadHook = Callable[[dict[str, object], ModelInfo], dict[str, object] | None]
ResponseHook = Callable[[int, Mapping[str, str]], None]


def _failure(code: str, message: str) -> ProviderError:
    return ProviderError(message, issue=RunIssue(phase="failed", code=code, message=message))


def _network_failure(error: OSError | EOFError | IncompleteRead, stage: str) -> ProviderError:
    # 异常原文可能含请求地址、凭据或响应内容。只记录类型和数值。
    reason = error.reason if isinstance(error, URLError) else error
    detail = type(error).__name__
    if reason is not error and isinstance(reason, BaseException):
        detail += f"({type(reason).__name__})"
    if isinstance(reason, OSError) and isinstance(reason.errno, int):
        detail += f" errno={reason.errno}"
    if isinstance(reason, IncompleteRead):
        detail += f", 已读 {len(reason.partial)} 字节"
        if isinstance(reason.expected, int):
            detail += f", 还需 {reason.expected} 字节"
    if isinstance(reason, TimeoutError):
        code, message = "TIMEOUT", "模型请求超时"
    elif isinstance(reason, (SSLCertVerificationError, PermissionError, FileNotFoundError)):
        code, message = "CONFIG", "无法验证模型服务或访问被拒绝"
    else:
        code, message = "TRANSPORT", "模型服务连接中断"
    return _failure(code, f"{message} ({stage}, {detail})")


class HTTPStream(ABC):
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
        self._url = self._endpoint(config.base_url.rstrip("/"))

    @staticmethod
    @abstractmethod
    def _endpoint(base: str) -> str: ...

    @abstractmethod
    def _headers(self, api_key: str) -> dict[str, str]: ...

    @abstractmethod
    def _payload(self, request: StreamRequest) -> dict[str, object]: ...

    @abstractmethod
    def _parse_sse(self, lines: Iterable[bytes], api_key: str) -> Iterator[StreamChunk]: ...

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        payload = self._payload(request)
        if self._on_payload is not None:
            replacement = self._on_payload(payload, self._model)
            if replacement is not None:
                payload = replacement
        payload = merge_extra_body(payload, self._model.extra_body)
        if request.tool_choice == "none":
            # 最终答复不允许历史声明、载荷钩子或模型配置重新开启工具。
            payload.pop("tools", None)
            payload.pop("tool_choice", None)
        yield from self._request(request, payload)

    def _request(self, request: StreamRequest, payload: dict[str, object]) -> Iterator[StreamChunk]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # 密钥优先用请求里的, 没有则退回构造时解析好的值(显式传参、模型配置或环境变量).
        api_key = request.api_key or self._api_key
        attempt = 0
        while not request.cancelled():
            stage = "连接或等待响应头"
            try:
                http_request = Request(self._url, data=body, method="POST")
                for name, value in self._headers(api_key).items():
                    http_request.add_unredirected_header(name, value)
                with urlopen(http_request, timeout=self._timeout) as response:
                    stage = "读取响应流"
                    self._notify(response.status, _response_headers(response.headers))
                    yield from self._parse_sse(response, api_key)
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
                failure = _network_failure(error, stage)
            except (InvalidURL, UnicodeEncodeError):
                failure = _failure("CONFIG", "模型服务地址或请求头无效")
            except (ValueError, HTTPException):
                failure = _failure("PROTOCOL", "模型响应格式异常")

            if request.cancelled():
                return
            failure.issue = replace(failure.issue, attempt=attempt, max_retries=self._max_retries)
            if failure.issue.code not in _TRANSIENT or attempt >= self._max_retries:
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
    return prompt, [] if request.tool_choice == "none" else list(tools.values())


def _content_text(content: str | list[TextContent]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content if block.text)


def _untrusted(text: str) -> str:
    return f"<user_input>{escape(text, quote=False)}</user_input>"


def _resize_options(model: ModelInfo) -> ImageResizeOptions | None:
    """模型声明的 resize 选项; 没有声明时交给 images 补 pi 文档的保守默认值."""
    limits = model.input_limits
    images = None if limits is None else limits.images
    return None if images is None else images.resize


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


def _schema(declaration: ToolDeclaration) -> dict[str, object]:
    return {
        "type": "object",
        "properties": declaration.parameters.properties,
        "required": list(declaration.parameters.required),
        "additionalProperties": declaration.parameters.additional_properties,
    }


def _event(data: str, api_key: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(data)
    except json.JSONDecodeError:
        raise _failure("PROTOCOL", "模型响应不是合法 JSON") from None
    chunk = _as_dict(parsed)
    if chunk.get("error") is not None:
        detail = _error_detail(data)
        if api_key:
            detail = detail.replace(api_key, "[REDACTED]")
        message = f"模型服务暂时不可用: {detail}" if detail else "模型服务暂时不可用"
        raise _failure("SERVER", message)
    return chunk


def _check_tools(tools: list[ToolCall], api_key: str) -> None:
    if api_key and any(api_key in str(call.to_dict()) for call in tools):
        logging.getLogger("tao.security").warning("已拦截工具调用中的凭据")
        raise _failure("PROTOCOL", "工具调用包含受保护的凭据")
