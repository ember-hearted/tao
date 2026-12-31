"""Lark HTTP 请求边界与标准库传输."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from ai.message import JsonValue

from .proxy import open_request


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None = None
    timeout: float = 30.0


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class LarkHttp(Protocol):
    async def send(self, request: HttpRequest) -> HttpResponse: ...


class UrllibLarkHttp:
    """默认传输: 在线程里发标准库 HTTP 请求, 把非 2xx 也当作响应返回."""

    def __init__(self, proxy: str = "") -> None:
        self._proxy = proxy

    async def send(self, request: HttpRequest) -> HttpResponse:
        def run() -> HttpResponse:
            req = urllib.request.Request(
                request.url,
                data=request.body,
                headers=request.headers,
                method=request.method,
            )
            try:
                with open_request(req, timeout=request.timeout, setting=self._proxy) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    return HttpResponse(
                        status=response.status,
                        headers=headers,
                        body=response.read(),
                    )
            except urllib.error.HTTPError as error:
                headers = {key.lower(): value for key, value in error.headers.items()}
                return HttpResponse(
                    status=error.code,
                    headers=headers,
                    body=error.read(),
                )

        return await asyncio.to_thread(run)


def parse_json_body(text: str) -> JsonValue:
    if not text:
        return None
    try:
        value = cast(object, json.loads(text))
    except json.JSONDecodeError:
        return text
    return cast_json(value)


def cast_json(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list):
        return [cast_json(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        for key, item in cast(dict[object, object], value).items():
            if isinstance(key, str):
                result[key] = cast_json(item)
        return result
    return str(value)


def header(headers: Mapping[str, str], name: str) -> str | None:
    lower = name.lower()
    for key, value in headers.items():
        if key.lower() == lower:
            return value
    return None


__all__ = (
    "HttpRequest",
    "HttpResponse",
    "LarkHttp",
    "UrllibLarkHttp",
    "cast_json",
    "header",
    "parse_json_body",
)
