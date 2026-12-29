"""Lark OpenAPI 错误与平台错误分类."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal, cast

from ai.message import JsonValue

type LarkErrorKind = Literal[
    "invalid",
    "permission",
    "not-found",
    "rate-limit",
    "limit",
    "retryable",
    "fatal",
]
type Published = Literal["no", "unknown"]

EXPIRED_EDIT_WINDOW = 230075


@dataclass(frozen=True, slots=True)
class LarkErrorRule:
    kind: LarkErrorKind
    message: str
    retry_after_ms: int | None = None


LARK_ERRORS: dict[int, LarkErrorRule] = {
    230001: LarkErrorRule("invalid", "the platform rejected a parameter of the request"),
    10003: LarkErrorRule("invalid", "the app id or app secret is not accepted"),
    10014: LarkErrorRule("permission", "the app id or app secret is not accepted"),
    230013: LarkErrorRule(
        "permission",
        "the user or chat is outside the application availability scope",
    ),
    230017: LarkErrorRule("invalid", "the file key was uploaded by another application"),
    230018: LarkErrorRule("permission", "this group only accepts messages from designated members"),
    230020: LarkErrorRule("rate-limit", "the platform is rate limiting this bot"),
    230025: LarkErrorRule("limit", "the card has too many elements"),
    230027: LarkErrorRule("invalid", "urgent notification is not supported in this chat"),
    230028: LarkErrorRule(
        "permission",
        "the message is blocked by the tenant data-protection policy",
    ),
    230035: LarkErrorRule("permission", "the bot is muted in this chat"),
    230038: LarkErrorRule("permission", "cross-tenant direct messages are not allowed"),
    230053: LarkErrorRule("permission", "the user does not accept messages from this bot"),
    230054: LarkErrorRule("invalid", "this message does not accept a reply"),
    230066: LarkErrorRule("invalid", "this message cannot be forwarded"),
    230071: LarkErrorRule("invalid", "this chat rejects threaded replies"),
    230073: LarkErrorRule("permission", "messages of this chat cannot be edited"),
    230074: LarkErrorRule("permission", "messages of this chat cannot be edited"),
    EXPIRED_EDIT_WINDOW: LarkErrorRule(
        "limit",
        "the message can no longer be edited (its edit window has passed)",
    ),
    11232: LarkErrorRule("rate-limit", "the platform is rate limiting this application"),
    300305: LarkErrorRule("limit", "the card exceeds the platform size limit"),
    99991672: LarkErrorRule("permission", "the application lacks a scope required by this request"),
}


class LarkApiError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status: int | None = None,
        body: JsonValue = None,
        retry_after_ms: int | None = None,
        published: Published | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.body = body
        self.retry_after_ms = retry_after_ms
        self.published = published


class LarkPlatformError(Exception):
    def __init__(
        self,
        kind: LarkErrorKind,
        message: str,
        *,
        code: int | str | None = None,
        retry_after_ms: int | None = None,
        published: Published = "unknown",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code
        self.retry_after_ms = retry_after_ms
        self.published = published

    @property
    def retryable(self) -> bool:
        return self.kind in ("retryable", "rate-limit")


def _rule_for_status(status: int) -> LarkErrorRule:
    if status in (401, 403):
        return LarkErrorRule("permission", "the platform refused the credentials or permission")
    if status == 404:
        return LarkErrorRule("not-found", "the platform reports the target as absent")
    if status == 429:
        return LarkErrorRule("rate-limit", "the platform is rate limiting this bot")
    if status >= 500:
        return LarkErrorRule("retryable", "the platform failed to answer")
    return LarkErrorRule("invalid", "the platform rejected the request")


def rule_for(code: int) -> LarkErrorRule | None:
    return LARK_ERRORS.get(code)


def _published_of(error: BaseException) -> Published | None:
    raw = getattr(error, "published", None)
    if raw in ("no", "unknown"):
        return raw
    return None


def classify(error: BaseException) -> LarkPlatformError:
    if isinstance(error, LarkPlatformError):
        return error
    if isinstance(error, asyncio.CancelledError):
        return LarkPlatformError("fatal", "the request was cancelled", published="unknown")
    if isinstance(error, LarkApiError):
        if error.code is None and error.status is None:
            return LarkPlatformError(
                "retryable",
                str(error),
                published=cast(Published, error.published or "unknown"),
            )
        rule = rule_for(error.code) if error.code is not None else None
        fallback = rule or (_rule_for_status(error.status) if error.status is not None else None)
        kind: LarkErrorKind = fallback.kind if fallback is not None else "invalid"
        if error.published is not None:
            published = cast(Published, error.published)
        elif error.code is not None or (error.status is not None and error.status < 500):
            published = cast(Published, "no")
        else:
            published = cast(Published, "unknown")
        if rule is not None:
            message = rule.message
        else:
            base = fallback.message if fallback is not None else "the platform rejected the request"
            suffix = "" if error.code is None else f" ({error.code})"
            message = f"{base}{suffix}: {error}"
        return LarkPlatformError(
            kind,
            message,
            code=error.code,
            retry_after_ms=error.retry_after_ms or (fallback.retry_after_ms if fallback else None),
            published=published,
        )
    published = _published_of(error)
    if isinstance(error, TimeoutError | OSError):
        return LarkPlatformError(
            "retryable",
            str(error) or "Lark request failed",
            published=published or "unknown",
        )
    message = str(error) or "Lark request failed"
    return LarkPlatformError(
        "retryable",
        message,
        published=published or "unknown",
    )


__all__ = (
    "EXPIRED_EDIT_WINDOW",
    "LARK_ERRORS",
    "LarkApiError",
    "LarkErrorKind",
    "LarkErrorRule",
    "LarkPlatformError",
    "Published",
    "classify",
    "rule_for",
)
