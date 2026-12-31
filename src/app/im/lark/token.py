"""Tenant access token 缓存、提前刷新与单飞请求."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import cast

from ai.message import JsonValue

from .errors import LarkApiError, LarkErrorKind, LarkPlatformError, classify
from .http import HttpRequest, LarkHttp, parse_json_body

TENANT_ACCESS_TOKEN_PATH = "auth/v3/tenant_access_token/internal"

type TokenPoster = Callable[[str, dict[str, JsonValue]], Awaitable[JsonValue]]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _as_object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise LarkPlatformError("retryable", f"{what} 不是对象", published="no")
    return cast(dict[str, JsonValue], value)


def http_token_poster(http: LarkHttp) -> TokenPoster:
    """把 tenant token 请求交给给定 HTTP 传输, 供 adapter 与一次性命令共用."""

    async def post(url: str, payload: dict[str, JsonValue]) -> JsonValue:
        request = HttpRequest(
            method="POST",
            url=url,
            headers={"Content-Type": "application/json; charset=utf-8"},
            body=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
        )
        response = await http.send(request)
        return parse_json_body(response.text())

    return post


class AccessToken:
    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        base_url: str,
        post: TokenPoster,
        refresh_before_ms: int = 30 * 60_000,
        now: Callable[[], int] = _now_ms,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/") + "/"
        self._post = post
        self._refresh_before_ms = refresh_before_ms
        self._now = now
        self._value: str | None = None
        self._expires_at: int | None = None
        self._pending: asyncio.Task[str] | None = None

    @property
    def token(self) -> str | None:
        return self._value

    @property
    def expires_at(self) -> int | None:
        return self._expires_at

    @property
    def _usable(self) -> bool:
        return (
            self._value is not None
            and self._expires_at is not None
            and self._now() < self._expires_at - self._refresh_before_ms
        )

    @property
    def _live(self) -> bool:
        return (
            self._value is not None
            and self._expires_at is not None
            and self._now() < self._expires_at
        )

    def invalidate(self) -> None:
        self._value = None
        self._expires_at = None

    async def get(self) -> str:
        if self._usable and self._value is not None:
            return self._value
        pending = self._pending
        if pending is None:
            pending = asyncio.create_task(self._refresh(), name="tao-lark-token")
            self._pending = pending

            def clear(done: asyncio.Task[str]) -> None:
                if self._pending is done:
                    self._pending = None

            pending.add_done_callback(clear)
        return await asyncio.shield(pending)

    async def _refresh(self) -> str:
        url = self.base_url + TENANT_ACCESS_TOKEN_PATH
        payload: dict[str, JsonValue] = {
            "app_id": self.app_id,
            "app_secret": self.app_secret,
        }
        try:
            raw = await self._post(url, payload)
        except asyncio.CancelledError:
            if self._live and self._value is not None:
                return self._value
            raise
        except Exception as error:
            if self._live and self._value is not None:
                return self._value
            if isinstance(error, LarkApiError):
                raise self._unpublished(error) from error
            classified = classify(error)
            raise self._unpublished_platform(classified) from error
        result = _as_object(raw, "Lark tenant token 响应")
        token = result.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            if self._live and self._value is not None:
                return self._value
            code = result.get("code")
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                message = result.get("msg")
                detail = message if isinstance(message, str) and message else "unknown error"
                raise LarkApiError(
                    f"tenant access token rejected: {detail}",
                    code=code,
                    status=200,
                    body=result,
                    published="no",
                )
            raise LarkPlatformError(
                "retryable",
                "Lark tenant access-token response carried no tenant_access_token",
                code="invalid-token-response",
                published="no",
            )
        expire_raw = result.get("expire")
        expire = 0.0
        if isinstance(expire_raw, int | str) and not isinstance(expire_raw, bool):
            try:
                expire = float(expire_raw)
            except ValueError:
                expire = 0.0
        lifetime_ms = int(expire * 1000) if expire > 0 else 7_200_000
        self._value = token
        self._expires_at = self._now() + lifetime_ms
        return token

    @staticmethod
    def _unpublished(error: LarkApiError) -> LarkApiError:
        if error.published == "no":
            return error
        return LarkApiError(
            str(error),
            code=error.code,
            status=error.status,
            body=error.body,
            retry_after_ms=error.retry_after_ms,
            published="no",
        )

    @staticmethod
    def _unpublished_platform(error: LarkPlatformError) -> LarkPlatformError:
        if error.published == "no":
            return error
        return LarkPlatformError(
            cast(LarkErrorKind, error.kind),
            error.message,
            code=error.code,
            retry_after_ms=error.retry_after_ms,
            published="no",
        )


__all__ = (
    "TENANT_ACCESS_TOKEN_PATH",
    "AccessToken",
    "TokenPoster",
    "http_token_poster",
)
