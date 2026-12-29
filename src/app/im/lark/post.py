"""Lark post 富文本消息渲染."""

from __future__ import annotations

from ai.message import JsonValue


def render_post(
    markdown: str,
    *,
    title: str | None = None,
    locale: str = "zh_cn",
) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {
        "content": [
            [
                {
                    "tag": "md",
                    "text": markdown,
                }
            ]
        ]
    }
    if title is not None:
        body["title"] = title
    return {locale: body}


__all__ = ("render_post",)
