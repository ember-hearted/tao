"""飞书 / Lark OpenAPI 客户端与多部分上传."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from ai.message import JsonValue

from .errors import LarkApiError
from .http import HttpRequest, HttpResponse, LarkHttp, header, parse_json_body

type QueryValue = str | int | None


def _bearer(token: str) -> str:
    return f"Bearer {token}"


@dataclass(frozen=True, slots=True)
class LarkResource:
    data: bytes
    mime: str | None = None


def _object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise LarkApiError(f"Lark answered without {what}", status=200, published="unknown")
    return cast(dict[str, JsonValue], value)


def _required_key(value: JsonValue, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise LarkApiError(f"Lark answered without {what}", status=200, published="unknown")
    return value


def _as_int(value: JsonValue) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _multipart(
    boundary: str,
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes, str]],
) -> bytes:
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode()
        )
    for name, filename, content, content_type in files:
        safe_name = filename.replace('"', "_")
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{safe_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
            + content
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks)


class LarkApi:
    def __init__(
        self,
        *,
        http: LarkHttp,
        base_url: str,
        token: Callable[[], Awaitable[str]],
        authorize: Callable[[str], str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._http = http
        self.base_url = base_url.rstrip("/") + "/"
        self._token = token
        self._authorize: Callable[[str], str] = authorize or _bearer
        self.timeout = timeout

    def resolve(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return urljoin(self.base_url, path.lstrip("/"))

    def _url(self, path: str, params: Mapping[str, QueryValue] | None) -> str:
        url = self.resolve(path)
        if not params:
            return url
        query = urlencode([(key, str(value)) for key, value in params.items() if value is not None])
        if not query:
            return url
        parts = urlsplit(url)
        merged = f"{parts.query}&{query}" if parts.query else query
        return urlunsplit((parts.scheme, parts.netloc, parts.path, merged, parts.fragment))

    async def _send(
        self,
        method: str,
        path: str,
        *,
        data: JsonValue = None,
        raw: bytes | None = None,
        params: Mapping[str, QueryValue] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        url = self._url(path, params)
        token = await self._token()
        request_headers: dict[str, str] = {"Authorization": self._authorize(token)}
        if headers:
            request_headers.update(headers)
        body = raw
        if body is None and data is not None:
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            request_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        request = HttpRequest(
            method=method,
            url=url,
            headers=request_headers,
            body=body,
            timeout=self.timeout,
        )
        try:
            return await self._http.send(request)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise LarkApiError(f"{method} {url} failed: {error}") from error

    async def request(
        self,
        method: str,
        path: str,
        *,
        data: JsonValue = None,
        raw: bytes | None = None,
        params: Mapping[str, QueryValue] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        response = await self._send(
            method,
            path,
            data=data,
            raw=raw,
            params=params,
            headers=headers,
        )
        body = parse_json_body(response.text())
        code = _as_int(body.get("code")) if isinstance(body, dict) else None
        msg = body.get("msg") if isinstance(body, dict) else None
        retry_after = _retry_after_ms(response)
        if response.status >= 400:
            raise LarkApiError(
                f"{method} {path} answered {response.status}",
                code=code,
                status=response.status,
                body=body,
                retry_after_ms=retry_after,
            )
        if code is not None and code != 0:
            detail = f": {msg}" if isinstance(msg, str) and msg else ""
            raise LarkApiError(
                f"{method} {path} answered code {code}{detail}",
                code=code,
                status=response.status,
                body=body,
            )
        if isinstance(body, dict):
            return cast(dict[str, JsonValue], body)
        return {"code": 0}

    async def answer(
        self,
        method: str,
        path: str,
        *,
        data: JsonValue = None,
        raw: bytes | None = None,
        params: Mapping[str, QueryValue] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> JsonValue:
        envelope = await self.request(
            method,
            path,
            data=data,
            raw=raw,
            params=params,
            headers=headers,
        )
        payload = envelope.get("data")
        if payload is None:
            raise LarkApiError(
                f"{method} {path} answered without data",
                status=200,
                published="unknown",
                body=envelope,
            )
        return payload

    async def _answer_object(
        self,
        method: str,
        path: str,
        *,
        data: JsonValue = None,
        params: Mapping[str, QueryValue] | None = None,
    ) -> dict[str, JsonValue]:
        payload = await self.answer(method, path, data=data, params=params)
        return _object(payload, "data")

    async def get_bot_info(self) -> dict[str, JsonValue]:
        body = await self.request("GET", "/bot/v3/info")
        bot = body.get("bot")
        if not isinstance(bot, dict):
            raise LarkApiError(
                "GET /bot/v3/info answered without bot identity",
                status=200,
                body=body,
            )
        return cast(dict[str, JsonValue], bot)

    async def create_message(
        self,
        receive_id_type: str,
        body: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        answer = await self._answer_object(
            "POST",
            "/im/v1/messages",
            data=body,
            params={"receive_id_type": receive_id_type},
        )
        _required_key(answer.get("message_id"), "message id")
        return answer

    async def reply_message(
        self,
        message_id: str,
        body: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        answer = await self._answer_object(
            "POST",
            f"/im/v1/messages/{message_id}/reply",
            data=body,
        )
        _required_key(answer.get("message_id"), "message id")
        return answer

    async def update_message(self, message_id: str, body: dict[str, JsonValue]) -> None:
        await self.request("PUT", f"/im/v1/messages/{message_id}", data=body)

    async def patch_message(self, message_id: str, content: str) -> None:
        await self.request(
            "PATCH",
            f"/im/v1/messages/{message_id}",
            data={"content": content},
        )

    async def delete_message(self, message_id: str) -> None:
        await self.request("DELETE", f"/im/v1/messages/{message_id}")

    async def get_message(
        self,
        message_id: str,
        *,
        query: Mapping[str, QueryValue] | None = None,
    ) -> list[JsonValue]:
        answer = await self._answer_object(
            "GET",
            f"/im/v1/messages/{message_id}",
            params=query,
        )
        items = answer.get("items")
        return cast(list[JsonValue], items) if isinstance(items, list) else []

    async def list_messages(
        self,
        *,
        query: Mapping[str, QueryValue],
    ) -> dict[str, JsonValue]:
        return await self._answer_object("GET", "/im/v1/messages", params=query)

    async def list_chats(
        self,
        *,
        query: Mapping[str, QueryValue] | None = None,
    ) -> dict[str, JsonValue]:
        return await self._answer_object("GET", "/im/v1/chats", params=query)

    async def get_chat(
        self,
        chat_id: str,
        *,
        query: Mapping[str, QueryValue] | None = None,
    ) -> dict[str, JsonValue]:
        return await self._answer_object(
            "GET",
            f"/im/v1/chats/{chat_id}",
            params=query,
        )

    async def get_chat_members(
        self,
        chat_id: str,
        *,
        query: Mapping[str, QueryValue] | None = None,
    ) -> dict[str, JsonValue]:
        return await self._answer_object(
            "GET",
            f"/im/v1/chats/{chat_id}/members",
            params=query,
        )

    async def _download(self, path: str, params: Mapping[str, QueryValue] | None) -> LarkResource:
        response = await self._send("GET", path, params=params)
        if response.status >= 400:
            body = parse_json_body(response.text())
            code = _as_int(body.get("code")) if isinstance(body, dict) else None
            raise LarkApiError(
                f"GET {path} answered {response.status}",
                code=code,
                status=response.status,
                body=body,
                retry_after_ms=_retry_after_ms(response),
            )
        return LarkResource(data=response.body, mime=header(response.headers, "content-type"))

    async def get_resource(
        self,
        message_id: str,
        file_key: str,
        type: str,
    ) -> LarkResource:
        return await self._download(
            f"/im/v1/messages/{message_id}/resources/{file_key}",
            {"type": type},
        )

    async def get_image(self, image_key: str) -> LarkResource:
        return await self._download(f"/im/v1/images/{image_key}", None)

    async def upload_image(
        self,
        data: bytes,
        name: str,
        media_type: str | None = None,
    ) -> str:
        boundary = f"----tao{secrets.token_hex(12)}"
        raw = _multipart(
            boundary,
            [("image_type", "message")],
            [("image", name, data, media_type or "application/octet-stream")],
        )
        answer = await self.request(
            "POST",
            "/im/v1/images",
            raw=raw,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        payload = _object(answer.get("data"), "image_key")
        return _required_key(payload.get("image_key"), "image key")

    async def upload_file(
        self,
        data: bytes,
        name: str,
        file_type: str,
        *,
        duration: int | None = None,
    ) -> str:
        boundary = f"----tao{secrets.token_hex(12)}"
        fields = [("file_type", file_type), ("file_name", name)]
        if duration is not None:
            fields.append(("duration", str(duration)))
        raw = _multipart(
            boundary,
            fields,
            [("file", name, data, "application/octet-stream")],
        )
        answer = await self.request(
            "POST",
            "/im/v1/files",
            raw=raw,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        payload = _object(answer.get("data"), "file_key")
        return _required_key(payload.get("file_key"), "file key")

    async def create_reaction(self, message_id: str, emoji_type: str) -> None:
        await self.request(
            "POST",
            f"/im/v1/messages/{message_id}/reactions",
            data={"reaction_type": {"emoji_type": emoji_type}},
        )

    async def list_reactions(
        self,
        message_id: str,
        *,
        query: Mapping[str, QueryValue] | None = None,
    ) -> dict[str, JsonValue]:
        return await self._answer_object(
            "GET",
            f"/im/v1/messages/{message_id}/reactions",
            params=query,
        )


def _retry_after_ms(response: HttpResponse) -> int | None:
    raw = header(response.headers, "retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return int(seconds * 1000) if seconds > 0 else None


__all__ = ("LarkApi", "LarkResource", "QueryValue")
