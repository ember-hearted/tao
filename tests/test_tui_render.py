from __future__ import annotations

import re
from dataclasses import replace
from unittest.mock import patch

import pytest

from app.client import Snapshot
from app.tui_cells import cells
from app.tui_render import Transcript, logo, preview_rows

_EMPTY = Snapshot("s", ".", "demo", False, "", [], "", None, [], "")
_SGR = re.compile(r"\x1b\[[0-9;]*m")


def _view(snapshot: Snapshot, *, thinking: bool = False, tools: bool = False) -> str:
    rows = Transcript().render(snapshot, 80, show_thinking=thinking, expand_tools=tools)
    return _SGR.sub("", "\n".join(rows))


def test_failed_assistant_keeps_partial_text_and_reports_once() -> None:
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "assistant", "error": "旧错误"},
            {
                "role": "assistant",
                "text": "部分回答",
                "error": "原始错误",
                "issue": {"phase": "failed", "description": "超时。请稍后重试。"},
            },
        ],
        error="原始错误",
    )
    visible = _view(snapshot)
    assert visible.index("旧错误") < visible.index("部分回答") < visible.index("超时")
    assert visible.count("超时。请稍后重试。") == 1 and "原始错误" not in visible
    assert "服务错误" in _view(replace(_EMPTY, error="服务错误"))


def test_stopped_assistant_does_not_report_failure() -> None:
    stopped = replace(
        _EMPTY,
        messages=[{"role": "assistant", "stopped": True, "error": "请求失败"}],
        error="请求失败",
    )
    assert _view(stopped).strip() == "已中止"


def test_markdown_and_streamed_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = replace(
        _EMPTY,
        running=True,
        messages=[
            {"role": "user", "text": "保留 **原文**"},
            {
                "role": "assistant",
                "thinking": "历史思考",
                "text": "## 检查\n\n**结果**\n下一行\n\n```python\nprint(123)\n```",
            },
        ],
        draft="正在回答",
        draft_thinking="当前思考",
    )
    visible = _view(snapshot)
    assert "保留 **原文**" in visible
    assert "结果\n 下一行" in visible and "print(123)" in visible
    assert "```" not in visible and "##" not in visible and "正在回答" not in visible
    assert "历史思考" not in visible and "当前思考" not in visible
    assert "正在回答" in preview_rows(snapshot, 80, show_thinking=False)[-1]
    assert "思考中" in preview_rows(replace(snapshot, draft=""), 80, show_thinking=False)[0]
    full = _view(snapshot, thinking=True)
    assert full.index("历史思考") < full.index("检查") and "当前思考" not in full
    monkeypatch.setenv("NO_COLOR", "1")
    rows = Transcript().render(snapshot, 80, show_thinking=True, expand_tools=True)
    assert "\n".join(rows) == full


def test_user_message_wrap_and_reply_are_distinct_without_color(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "查看目录\n列出文件"},
            {"role": "assistant", "text": "这是结果"},
        ],
    )
    lines = _view(snapshot).splitlines()
    assert [line.rstrip() for line in lines] == [" > 查看目录", "   列出文件", "", " 这是结果"]
    assert cells(lines[0]) == cells(lines[1]) == 80


def test_reminders_do_not_hide_an_attached_request_or_interpret_escape_sequences() -> None:
    text = (
        '<system-reminder kind="project-context">\n内部说明\n</system-reminder>\n'
        '<system-reminder kind="other">\n\x1b[2J详情\n</system-reminder>\n'
        "我的问题\n补充要求"
    )
    snapshot = replace(_EMPTY, messages=[{"role": "user", "text": text}])
    compact = _view(snapshot).splitlines()
    assert "project-context" in compact[0] and "other" in compact[1]
    assert [line.strip() for line in compact[2:] if line.strip()] == ["> 我的问题", "补充要求"]
    full = _view(snapshot, tools=True)
    assert "内部说明" in full and "详情" in full and "\x1b" not in full


def test_compact_tools_pair_by_step_and_show_errors() -> None:
    snapshot = replace(
        _EMPTY,
        running=True,
        messages=[
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "a", "name": "read", "arguments": {"path": "a.md", "limit": 24}},
                    {"id": "b", "name": "grep", "arguments": {"pattern": "test"}},
                ],
            },
            {"role": "tool", "tool_call_id": "b", "text": "出错", "is_error": True},
            {"role": "tool", "tool_call_id": "a", "text": "文件内容", "duration_ms": 61},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "a",
                        "name": "job_output",
                        "arguments": {"job_id": "job42", "wait": True},
                    },
                ],
            },
        ],
    )
    compact = _view(snapshot)
    summary, hint = compact.splitlines()
    assert "3 次工具" in summary and "失败" in summary and "执行中" in summary
    assert "job42" in summary and "Ctrl+O" in hint and "Ctrl+T" not in hint
    assert "文件内容" not in compact and "limit" not in compact
    expanded = _view(snapshot, tools=True)
    assert "read · 完成 · 61 ms · a.md" in expanded and "grep · 失败 · test" in expanded
    assert "文件内容" in expanded and '"limit": 24' in expanded
    assert expanded.index("文件内容") < expanded.index("出错") < expanded.index("job42")


def test_stopped_and_unpaired_tools() -> None:
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "tool", "name": "read", "stopped": True, "is_error": True},
            {"role": "assistant", "tool_calls": [{"id": "x", "name": "job_list"}]},
        ],
    )
    assert "已中止" in _view(snapshot)
    visible = _view(snapshot, tools=True)
    assert "read · 已中止" in visible and "后台任务列表 · 无结果" in visible


def test_process_folds_stop_at_prose_and_cache_by_layout() -> None:
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "assistant", "thinking": "第一段", "tool_calls": [{"name": "ls", "id": "x"}]},
            {"role": "tool", "tool_call_id": "x", "text": "目录内容"},
            {"role": "assistant", "thinking": "第二段", "text": "中间正文"},
            {"role": "assistant", "thinking": "第三段", "text": "最终正文"},
        ],
    )
    view = Transcript()
    rows = view.render(snapshot, 80, show_thinking=False, expand_tools=False)
    assert (
        view.render(replace(snapshot, draft="更新"), 80, show_thinking=False, expand_tools=False)
        is rows
    )
    assert rows[0].startswith(logo()) and "Ctrl+T" in rows[1] and "Ctrl+O" in rows[1]
    text = "\n".join(rows)
    assert text.count(logo()) == 2 and text.index("中间正文") < text.rindex(logo()) < text.index(
        "最终正文"
    )
    assert "第一段" not in text and "目录内容" not in text
    thinking = "".join(view.render(snapshot, 80, show_thinking=True, expand_tools=False))
    assert thinking.index("第一段") < thinking.index("ls") < thinking.index("第二段")
    assert "目录内容" not in thinking
    tools = "".join(view.render(snapshot, 80, show_thinking=False, expand_tools=True))
    assert "目录内容" in tools and "第二段" not in tools


def test_live_rows_and_logo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    colored = logo()
    monkeypatch.setenv("NO_COLOR", "1")
    assert colored != logo() == _SGR.sub("", colored) and cells(logo()) == 5
    live = replace(_EMPTY, running=True, draft_thinking="思考内容\n下一行")
    summary, hint = preview_rows(live, 40, show_thinking=False)
    assert summary.startswith(logo()) and "思考内容" not in summary and "Ctrl+T" in hint
    assert "下一行" in "".join(preview_rows(live, 40, show_thinking=True))
    progress = replace(
        live, tool_progress=[{"name": "read", "bytes": 12}, {"name": "ls", "bytes": 8}]
    )
    summary, hint = preview_rows(progress, 60, show_thinking=False)
    assert "ls" in summary and "Ctrl+O" in hint and "Ctrl+T" in hint
    opened = preview_rows(progress, 60, show_thinking=True, expand_tools=True)
    assert "read" in "".join(opened) and "ls" in "".join(opened)
    assert "正文" in "".join(preview_rows(replace(progress, draft="正文"), 60, show_thinking=False))
    assert preview_rows(replace(live, pending={"question": "?"}), 40, show_thinking=False) == []
    assert all(cells(row) <= 4 for row in preview_rows(progress, 4, show_thinking=False))


@pytest.mark.parametrize("width", [8, 13, 44, 120])
def test_untrusted_output_stays_in_cells(width: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    payload = "\x1b[2J\x1b]52;c;abc\x07\x9b\u202e\n中文\n"
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": payload},
            {"role": "assistant", "text": payload + "[内容](https://example.org) &#x202e;"},
            {"role": "tool", "name": payload, "text": payload},
            {"role": "assistant", "text": "**回答**\n\n```other-unknown-language\n代码\n```"},
        ],
        pending={"kind": "approval", "tool": payload, "arguments": {"a": payload}},
        error=payload,
    )
    with patch("pygments.lexers.find_plugin_lexers") as plugins:
        rows = Transcript().render(snapshot, width, show_thinking=True, expand_tools=True)
    plugins.assert_not_called()
    visible = [_SGR.sub("", row) for row in rows]
    assert all(cells(row) <= width and row.isprintable() for row in visible)
    assert "代码" in "".join(row.strip() for row in visible)
    if width == 120:
        assert "内容 (https://example.org)" in "\n".join(visible)


def test_same_renderer_tracks_drafts_layout_and_active_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    view = Transcript()
    original = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "上一会话"},
            {
                "role": "assistant",
                "thinking": "上一步思考",
                "tool_calls": [{"id": "t", "name": "bash", "arguments": {"timeout": 123}}],
            },
        ],
        running=True,
        draft="草稿 A",
        pending={"kind": "question", "question": "确认吗"},
    )
    first = view.render(original, 80, show_thinking=False, expand_tools=False)
    assert "执行中" in "".join(first) and "确认吗" in "".join(first)
    assert "timeout" not in "".join(first) and "上一步思考" not in "".join(first)
    second = replace(original, draft="草稿 B", pending=None)
    live = "".join(view.render(second, 80, show_thinking=False, expand_tools=False))
    assert "草稿 B" not in live and "草稿 A" not in live and "确认吗" not in live
    assert "草稿 B" in preview_rows(second, 80, show_thinking=False)[-1]
    expanded = "".join(view.render(second, 80, show_thinking=True, expand_tools=True))
    assert "上一步思考" in expanded and "timeout" in expanded and "\x1b" in expanded
    monkeypatch.setenv("NO_COLOR", "1")
    plain = "".join(view.render(second, 80, show_thinking=True, expand_tools=True))
    assert plain == _SGR.sub("", expanded)
    narrow = view.render(second, 10, show_thinking=True, expand_tools=True)
    assert all(cells(row) <= 10 for row in narrow)
    stopped = replace(second, running=False, draft="")
    assert "无结果" in "".join(view.render(stopped, 80, show_thinking=False, expand_tools=False))
    switched = replace(_EMPTY, session_id="other", messages=[{"role": "user", "text": "新会话"}])
    current = "".join(view.render(switched, 80, show_thinking=False, expand_tools=False))
    assert "新会话" in current and "上一会话" not in current and "bash" not in current
