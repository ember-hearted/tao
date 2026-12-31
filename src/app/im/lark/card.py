"""Lark Card JSON 2.0 渲染与安全 markdown 转义."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import cast

from ai.message import JsonValue
from app.im.model import ImActivity, ImReasoningSegment, ImSegment, ImTextSegment, ImToolSegment

CARD_ELEMENT_LIMIT = 200
CARD_PAYLOAD_BYTES = 30_000
CARD_STEP_WINDOW = 3
CARD_DETAIL_CHARS = 600
_HISTORY_STEPS = 12


def _escape_plain(chunk: str) -> str:
    return chunk.replace("&", "&#38;").replace("<", "&#60;")


def _escape_inline(line: str) -> str:
    out: list[str] = []
    index = 0
    length = len(line)
    while index < length:
        if line[index] == "`":
            run_end = index
            while run_end < length and line[run_end] == "`":
                run_end += 1
            delimiter = line[index:run_end]
            end = line.find(delimiter, run_end)
            if end < 0:
                out.append(_escape_plain(line[index:]))
                break
            out.append(line[index : end + len(delimiter)])
            index = end + len(delimiter)
            continue
        next_tick = line.find("`", index)
        if next_tick < 0:
            out.append(_escape_plain(line[index:]))
            break
        out.append(_escape_plain(line[index:next_tick]))
        index = next_tick
    return "".join(out)


def escape_card_markdown(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines and text == "":
        return ""
    output: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for raw_line in lines:
        content = raw_line.rstrip("\r\n")
        newline = raw_line[len(content) :]
        stripped = content.lstrip(" ")
        indent = len(content) - len(stripped)
        if fence_char is None:
            if indent <= 3 and stripped.startswith(("```", "~~~")):
                marker = stripped[0]
                marker_len = len(stripped) - len(stripped.lstrip(marker))
                if marker_len >= 3 and not (marker == "`" and "`" in stripped[marker_len:]):
                    fence_char = marker
                    fence_len = marker_len
                    output.append(raw_line)
                    continue
            output.append(_escape_inline(content) + newline)
        else:
            output.append(raw_line)
            closing = content.strip()
            closing_indent = len(content) - len(content.lstrip(" "))
            if closing_indent <= 3 and len(closing) >= fence_len and set(closing) == {fence_char}:
                fence_char = None
                fence_len = 0
    return "".join(output)


def _plain_text(content: str) -> dict[str, JsonValue]:
    return {"tag": "plain_text", "content": content}


def _card_header(title: str, template: str | None) -> dict[str, JsonValue]:
    header: dict[str, JsonValue] = {"title": _plain_text(title)}
    if template is not None:
        header["template"] = template
    return header


def render_card(
    markdown: str,
    *,
    title: str | None = None,
    template: str | None = None,
    element_id: str = "content",
) -> dict[str, JsonValue]:
    card: dict[str, JsonValue] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "element_id": element_id,
                    "content": escape_card_markdown(markdown),
                    "text_align": "left",
                }
            ]
        },
    }
    if title is not None:
        card["header"] = _card_header(title, template)
    return card


def render_lead_card(text: str, *, callbacks: bool) -> dict[str, JsonValue]:
    if not callbacks:
        text += "\n\n查看团队 `/lead status` · 暂停派工 `/lead pause`"
    card = render_card(text, title="领队进度", template="blue")
    if callbacks:
        body = card["body"]
        assert isinstance(body, dict)
        elements = body["elements"]
        assert isinstance(elements, list)
        for label, action in (("查看详情", "lead_status"), ("暂停派工", "lead_pause")):
            elements.append(
                {
                    "tag": "button",
                    "text": _plain_text(label),
                    "type": "default",
                    "behaviors": [{"type": "callback", "value": {"action": action}}],
                }
            )
    return card


def render_prompt_card(
    text: str,
    choices: Sequence[tuple[str | None, str, bool]],
    request_id: str,
    *,
    allow_skip: bool = False,
    title: str | None = None,
    template: str | None = None,
    element_id: str = "content",
) -> dict[str, JsonValue]:
    hint = "点击按钮, 或直接回复文字作答。"
    if allow_skip:
        hint += "也可以发送 /skip 跳过。"
    numbered = any(len(label) > 12 or "\n" in label for _, label, _ in choices)
    if numbered:
        text += "\n\n" + "\n".join(f"{i}. {label}" for i, (_, label, _) in enumerate(choices, 1))
    elements: list[JsonValue] = [
        _markdown_element(element_id, escape_card_markdown(f"{text}\n\n{hint}"))
    ]
    for i, (value, label, recommended) in enumerate(choices, 1):
        caption = f"选择 {i}" if numbered else label
        elements.append(_choice_button(caption, request_id, value, primary=recommended))
    if allow_skip:
        elements.append(_choice_button("跳过", request_id, None, primary=False))
    card: dict[str, JsonValue] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": elements},
    }
    if title is not None:
        card["header"] = _card_header(title, template)
    return card


def render_prompt_receipt(text: str, status: str) -> dict[str, JsonValue]:
    card = render_card(text, title=_clip(status, 80))
    _enforce_limits(card)
    return card


def _choice_button(
    label: str,
    request_id: str,
    value: str | None,
    *,
    primary: bool,
) -> dict[str, JsonValue]:
    data = json.dumps(
        {"request_id": request_id, "value": value},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return {
        "tag": "button",
        "width": "fill",
        "text": _plain_text(label),
        "type": "primary" if primary else "default",
        "behaviors": [
            {
                "type": "callback",
                "value": {
                    "v4": {
                        "id": "im_choice",
                        "data": data,
                    }
                },
            }
        ],
    }


def _fence_length(text: str) -> int:
    longest = 0
    run = 0
    for char in text:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return max(3, longest + 1)


def _fenced_code(text: str) -> str:
    fence = "`" * _fence_length(text)
    body = text if text.endswith("\n") else f"{text}\n"
    return f"{fence}\n{body}{fence}"


def _inline_code(text: str) -> str:
    body = text.strip()
    longest = 0
    run = 0
    for char in body:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    delimiter = "`" * (longest + 1)
    if body.startswith("`") or body.endswith("`"):
        body = f" {body} "
    return f"{delimiter}{body}{delimiter}"


def _clip_detail(text: str) -> tuple[str, str]:
    omitted = len(text) - CARD_DETAIL_CHARS
    if omitted <= 0:
        return text, ""
    return text[:CARD_DETAIL_CHARS], f"\n\n<font color='grey'>已省略 {omitted} 字</font>"


def _detail_markdown(label: str, text: str) -> str:
    text, note = _clip_detail(text)
    stripped = text.strip()
    heading = f"<font color='grey'>{label}</font>"
    if not stripped:
        return heading + note
    if "\n" not in stripped and "\r" not in stripped:
        return f"{heading} {_inline_code(stripped)}{note}"
    return f"{heading}\n\n{_fenced_code(text)}{note}"


def _tool_detail(segment: ImToolSegment, element_id: str) -> list[JsonValue]:
    parts: list[str] = []
    if segment.args.strip():
        parts.append(_detail_markdown("参数", segment.args))
    if segment.result is not None:
        parts.append(_detail_markdown("结果", segment.result))
    if not parts:
        return []
    return [
        _markdown_element(
            f"{element_id}_detail",
            "\n\n".join(parts),
            size="notation",
            margin="0px 0px 0px 24px",
        )
    ]


def _markdown_element(
    element_id: str,
    content: str,
    *,
    size: str | None = None,
    margin: str | None = None,
) -> dict[str, JsonValue]:
    element: dict[str, JsonValue] = {
        "tag": "markdown",
        "element_id": element_id,
        "content": content,
        "text_align": "left",
    }
    if size is not None:
        element["text_size"] = size
    if margin is not None:
        element["margin"] = margin
    return element


# 折叠面板一律以 expanded=False 发出. 运行中展开、收尾 PATCH 成收起会在飞书客户端
# 留下空白块, 不要改回按状态展开.
def _panel_children(
    element_id: str,
    title: str,
    expanded: bool,
    elements: list[JsonValue],
    *,
    title_markdown: bool = False,
    header_background: str | None = "bg-white",
    icon_color: str = "grey",
) -> dict[str, JsonValue]:
    header: dict[str, JsonValue] = {
        "title": {
            "tag": "markdown",
            "content": title if title_markdown else escape_card_markdown(title),
        },
        "vertical_align": "center",
        "icon": {
            "tag": "standard_icon",
            "token": "down-small-ccm_outlined",
            "color": icon_color,
            "size": "12px 12px",
        },
        "icon_position": "left",
        "icon_expanded_angle": -180,
    }
    if header_background is not None:
        header["background_color"] = header_background
    return {
        "tag": "collapsible_panel",
        "element_id": element_id,
        "expanded": expanded,
        "header": header,
        "vertical_spacing": "4px",
        "padding": "2px 0px 2px 0px",
        "elements": elements,
    }


def _panel(
    element_id: str,
    title: str,
    expanded: bool,
    content: str,
    *,
    title_markdown: bool = False,
    body_size: str | None = None,
    body_margin: str | None = None,
    header_background: str | None = "bg-white",
    icon_color: str = "grey",
) -> dict[str, JsonValue]:
    return _panel_children(
        element_id,
        title,
        expanded,
        [
            _markdown_element(
                f"{element_id}_body",
                content,
                size=body_size,
                margin=body_margin,
            )
        ],
        title_markdown=title_markdown,
        header_background=header_background,
        icon_color=icon_color,
    )


def _short(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return f"{compact[: limit - 1]}…"


def _preview(text: str, limit: int = 48) -> str:
    tail = text.strip()[-240:]
    if not tail:
        return ""
    parts = re.split(r"\n|(?<=[\u3002\uff01\uff1f])|(?<=[.!?])\s+", tail)
    snippet = next((part.strip() for part in reversed(parts) if part.strip()), tail)
    return _short(snippet, limit)


_TOOL_STATUS: dict[str, str] = {
    "running": "运行中",
    "done": "完成",
    "error": "失败",
}


def _tool_summary(segment: ImToolSegment) -> str:
    parsed: object = None
    try:
        parsed = json.loads(segment.args)
    except (TypeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, dict):
        obj = cast(dict[str, object], parsed)
        for key in ("pattern", "query", "path", "command", "name", "description"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return _short(value.strip(), 60)
        if not obj:
            return ""
    return _short(segment.args, 60)


def _tool_title(segment: ImToolSegment) -> str:
    title = f"工具 {segment.name} · {_TOOL_STATUS[segment.status]}"
    summary = _tool_summary(segment)
    if summary:
        title = f"{title} · {summary}"
    return title


def _reasoning_panel(segment: ImReasoningSegment, element_id: str) -> dict[str, JsonValue]:
    preview = _preview(segment.text)
    suffix = f" · {escape_card_markdown(preview)}" if preview else ""
    title = f"<font color='grey'>思考过程</font>{suffix}"
    text, note = _clip_detail(segment.text)
    escaped = escape_card_markdown(text)
    lines = [
        f"*<font color='grey'>{line}</font>*" if line.strip() else line
        for line in escaped.splitlines()
    ]
    body = "\n".join(lines) + note
    return _panel(
        element_id,
        title,
        False,
        body,
        title_markdown=True,
        body_size="notation",
        body_margin="0px 0px 0px 24px",
    )


def _tool_panel(segment: ImToolSegment, element_id: str) -> dict[str, JsonValue]:
    name = escape_card_markdown(segment.name)
    status = _TOOL_STATUS[segment.status]
    status_color = {
        "running": "blue",
        "done": "green",
        "error": "red",
    }[segment.status]
    summary = _tool_summary(segment)
    suffix = f" · <font color='grey'>{escape_card_markdown(summary)}</font>" if summary else ""
    title = f"**工具 {name}** · <font color='{status_color}'>{status}</font>{suffix}"
    elements: list[JsonValue] = _tool_detail(segment, element_id)
    if not elements:
        elements = [
            _markdown_element(
                f"{element_id}_empty", "<font color='grey'>无参数与结果</font>", size="notation"
            )
        ]
    return _panel_children(
        element_id,
        title,
        False,
        elements,
        title_markdown=True,
        icon_color=status_color,
    )


def _step_groups(
    segments: list[tuple[int, ImSegment]],
) -> list[list[tuple[int, ImSegment]]]:
    steps: list[list[tuple[int, ImSegment]]] = []
    current: list[tuple[int, ImSegment]] = []
    for item in segments:
        if isinstance(item[1], ImReasoningSegment) and current:
            steps.append(current)
            current = []
        current.append(item)
    if current:
        steps.append(current)
    return steps


def _activity_preview(segments: list[tuple[int, ImSegment]]) -> str:
    for _, segment in reversed(segments):
        if isinstance(segment, ImReasoningSegment):
            continue
        if isinstance(segment, ImToolSegment):
            return _tool_title(segment)
        return _preview(segment.text)
    return ""


_PROCESS_STATUS: dict[str, tuple[str, str]] = {
    "running": ("blue", "进行中"),
    "done": ("green", "已完成"),
    "cancelled": ("neutral", "已停止"),
    "error": ("red", "失败"),
}


def _process_title(
    activity: ImActivity,
    steps: list[list[tuple[int, ImSegment]]],
    tool_count: int,
    preview: str,
) -> str:
    color, label = _PROCESS_STATUS[activity.status]
    parts = [f"{len(steps)} 步"]
    if tool_count:
        parts.append(f"{tool_count} 次工具")
    if preview:
        parts.append(escape_card_markdown(preview))
    stats = " · ".join(parts)
    return (
        f"**过程** <text_tag color='{color}'>{label}</text_tag> <font color='grey'>{stats}</font>"
    )


def _earlier_steps(steps: list[list[tuple[int, ImSegment]]], count: int) -> dict[str, JsonValue]:
    start = max(0, count - _HISTORY_STEPS)
    lines = [f"前 {start} 步已省略。完整过程见会话。"] if start else []
    for i in range(start, count):
        step = steps[i]
        summary = _activity_preview(step)
        first = step[0][1]
        if not summary and isinstance(first, ImReasoningSegment):
            summary = _preview(first.text)
        lines.append(f"Step {i + 1} · {escape_card_markdown(_short(summary, 60))}")
    return _panel(
        "history", f"更早步骤 · {count} 步", False, "\n".join(lines), body_size="notation"
    )


def _segment_element(index: int, segment: ImSegment) -> dict[str, JsonValue]:
    element_id = f"seg{index}"
    if isinstance(segment, ImReasoningSegment):
        return _reasoning_panel(segment, element_id)
    if isinstance(segment, ImToolSegment):
        return _tool_panel(segment, element_id)
    text, note = _clip_detail(segment.text)
    return _markdown_element(f"{element_id}_text", escape_card_markdown(text) + note)


def _fill_process(
    children: list[JsonValue], steps: list[list[tuple[int, ImSegment]]], card: dict[str, JsonValue]
) -> None:
    # 从最新片段向前装入完整组件, 预留省略提示和 JSON 逗号的空间。
    notice = _markdown_element("omitted", "部分过程已省略。完整过程见会话。", size="notation")
    budget = CARD_PAYLOAD_BYTES - _card_bytes(card) - _card_bytes(notice) - 1
    tags = CARD_ELEMENT_LIMIT - _count_elements(card) - 1
    earlier = max(0, len(steps) - CARD_STEP_WINDOW)
    for number in range(len(steps), earlier, -1):
        label = _markdown_element(
            f"step{number}_label",
            f"<text_tag color='neutral'>Step {number}</text_tag>",
            size="notation",
        )
        budget -= _card_bytes(label) + 1
        tags -= 1
        recent: list[JsonValue] = []
        for index, segment in reversed(steps[number - 1]):
            item = _segment_element(index, segment)
            budget -= _card_bytes(item) + 1
            tags -= _count_elements(item)
            if budget < 0 or tags < 0:
                if recent:
                    children[:0] = [label, *reversed(recent)]
                children.insert(0, notice)
                return
            recent.append(item)
        children[:0] = [label, *reversed(recent)]
    if earlier:
        history = _earlier_steps(steps, earlier)
        if _card_bytes(history) <= budget and _count_elements(history) <= tags:
            children.insert(0, history)
        else:
            children.insert(0, notice)


def _count_elements(value: object) -> int:
    if isinstance(value, list):
        items = cast(list[object], value)
        return sum(_count_elements(item) for item in items)
    if isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        return (1 if "tag" in mapping else 0) + sum(
            _count_elements(item) for item in mapping.values()
        )
    return 0


def _card_bytes(card: dict[str, JsonValue]) -> int:
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _clip(content: str, limit: int) -> str:
    if len(content) <= limit:
        return content
    if limit <= 1:
        return "…"
    return f"{content[: limit - 1]}…"


def _enforce_limits(card: dict[str, JsonValue]) -> None:
    body = cast(dict[str, JsonValue], card["body"])
    elements = cast(list[JsonValue], body["elements"])
    while _card_bytes(card) > CARD_PAYLOAD_BYTES:
        candidates = [
            element
            for element in elements
            if isinstance(element, dict)
            and element.get("tag") == "markdown"
            and len(cast(str, element["content"])) > 1
        ]
        if not candidates:
            break
        target = max(candidates, key=lambda item: len(cast(str, item["content"])))
        content = cast(str, target["content"])
        low, high = 1, len(content)
        best = 1
        while low <= high:
            middle = (low + high) // 2
            target["content"] = _clip(content, middle)
            if _card_bytes(card) <= CARD_PAYLOAD_BYTES:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        target["content"] = _clip(content, best)


def render_activity_card(
    activity: ImActivity,
    *,
    title: str | None = None,
    fallback: str | None = None,
) -> dict[str, JsonValue]:
    elements: list[JsonValue] = []
    indexed = list(enumerate(activity.segments))
    if indexed and isinstance(answer := indexed[-1][1], ImTextSegment):
        indexed.pop()
        elements.append(
            _markdown_element("answer", escape_card_markdown(answer.text), margin="8px 0px 0px 0px")
        )
    if not activity.segments:
        if fallback:
            placeholder = fallback
        elif activity.status == "running":
            placeholder = "正在处理..."
        else:
            placeholder = "(无文本回复)"
        elements.append(_markdown_element("fallback", escape_card_markdown(placeholder)))
    if activity.error:
        elements.append(
            _markdown_element(
                "error",
                f"<font color='red'>**错误**</font>\n\n{escape_card_markdown(activity.error)}",
            )
        )
    card: dict[str, JsonValue] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": elements},
    }
    if title is not None:
        card["header"] = _card_header(_clip(title, 200), None)
    if indexed:
        steps = _step_groups(indexed)
        tool_count = sum(isinstance(segment, ImToolSegment) for _, segment in indexed)
        preview = _short(_activity_preview(indexed), 100)
        children: list[JsonValue] = []
        elements.insert(
            0,
            _panel_children(
                "process",
                _process_title(activity, steps, tool_count, preview),
                False,
                children,
                title_markdown=True,
                header_background="grey-50",
                icon_color=_PROCESS_STATUS[activity.status][0],
            ),
        )
        _fill_process(children, steps, card)
    _enforce_limits(card)
    return card


def render_steer_card() -> dict[str, JsonValue]:
    field: dict[str, JsonValue] = {
        "tag": "input",
        "name": "message",
        "required": True,
        "placeholder": _plain_text("输入要补充给当前任务的消息"),
    }
    submit: dict[str, JsonValue] = {
        "tag": "button",
        "name": "submit",
        "text": _plain_text("插队"),
        "type": "primary",
        "form_action_type": "submit",
        "behaviors": [{"type": "callback", "value": {"action": "tao_steer"}}],
    }
    return {
        "schema": "2.0",
        "body": {"elements": [{"tag": "form", "name": "steer", "elements": [field, submit]}]},
    }


__all__ = (
    "CARD_DETAIL_CHARS",
    "CARD_ELEMENT_LIMIT",
    "CARD_PAYLOAD_BYTES",
    "CARD_STEP_WINDOW",
    "escape_card_markdown",
    "render_activity_card",
    "render_card",
    "render_lead_card",
    "render_prompt_card",
    "render_prompt_receipt",
    "render_steer_card",
)
