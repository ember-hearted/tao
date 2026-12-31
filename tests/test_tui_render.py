from __future__ import annotations

import re
from dataclasses import replace
from unittest.mock import patch

import pytest

from app.client import Snapshot
from app.tui_cells import cells
from app.tui_render import Transcript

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


def test_compaction_progress_and_history_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert "正在压缩" in _view(replace(_EMPTY, compacting=True))
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "旧问题"},
            {"role": "assistant", "text": "旧答复"},
            {
                "role": "compaction",
                "entry_id": "c1",
                "text": "摘要正文",
                "folded": 2,
                "tokens_before": 100,
                "tokens_after": 20,
            },
        ],
    )
    visible = _view(snapshot)
    assert "上下文压缩" in visible and "已压缩 2 条历史记录" in visible
    assert "约 20 tokens" in visible and "摘要正文" not in visible
    assert "摘要正文" in _view(snapshot, tools=True)


def test_stopped_assistant_does_not_report_failure() -> None:
    stopped = replace(
        _EMPTY,
        messages=[{"role": "assistant", "stopped": True, "error": "请求失败"}],
        error="请求失败",
    )
    assert _view(stopped).strip() == "τ 已中止"


def test_compaction_marker_after_turn_stays_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "问题"},
            {"role": "assistant", "text": "回答"},
            {
                "role": "compaction",
                "entry_id": "c1",
                "text": "摘要",
                "folded": 1,
                "tokens_after": 5,
            },
        ],
    )
    visible = _view(snapshot)
    assert visible.index("回答") < visible.index("上下文压缩")
    assert "已压缩 1 条历史记录" in visible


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
    assert "检查" in visible and "正在回答" in visible
    assert "历史思考" in visible and "当前思考" in visible
    assert "思考中" in _view(replace(snapshot, draft=""))
    full = _view(snapshot, thinking=True)
    assert full.index("历史思考") < full.index("检查") < full.index("当前思考")
    finished = _view(replace(snapshot, running=False))
    assert "结果\n  下一行" in finished and "print(123)" in finished
    assert "```" not in finished and "##" not in finished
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
    assert [line.rstrip() for line in lines] == [" > 查看目录", "   列出文件", "", "τ 这是结果"]
    assert cells(lines[0]) == cells(lines[1]) == 80


def test_assistant_tau_is_colored_once_per_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "assistant", "text": "第一行\n第二行"},
            {"role": "assistant", "text": "新消息"},
        ],
    )
    rows = Transcript().render(snapshot, 40, show_thinking=False, expand_tools=False)
    assert [_SGR.sub("", row) for row in rows] == ["τ 第一行", "  第二行", "", "τ 新消息"]
    first, second = (row.partition("τ")[0] for row in (rows[0], rows[-1]))
    assert _SGR.fullmatch(first) and _SGR.fullmatch(second) and first != second
    live = replace(snapshot, running=True, draft="新草稿", draft_thinking="分析")
    view = Transcript()
    for thinking in (False, True):
        preview = view.render(live, 40, show_thinking=thinking, expand_tools=False)
        assert _SGR.sub("", preview[-1]) == "  新草稿" and "".join(preview).count("τ") == 3
    draft_color = next(line.partition("τ")[0] for line in preview if "进行中" in line)
    done = replace(
        snapshot, messages=[*snapshot.messages, {"role": "assistant", "text": live.draft}]
    )
    final = view.render(done, 40, show_thinking=False, expand_tools=False)
    assert final[-1].partition("τ")[0] == draft_color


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
    assert "3 次工具" in compact and "1 失败" in compact and "执行中" in compact
    assert "job42" in compact and "grep · 失败 · test" in compact and "Ctrl+O" not in compact
    assert "文件内容" not in compact and "limit" not in compact
    expanded = _view(snapshot, tools=True)
    assert "read · 完成 · 61 ms · a.md" in expanded and "grep · 失败 · test" in expanded
    assert "文件内容" in expanded and '"limit": 24' in expanded
    assert expanded.index("文件内容") < expanded.index("出错") < expanded.index("job42")


def test_nested_folds_keep_failures_visible_and_details_independent() -> None:
    s = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "恢复", "timestamp": 500},
            {
                "role": "assistant",
                "text": "查找中",
                "thinking": "思路",
                "tool_calls": [{"name": "ls", "id": "x"}, {"name": "read", "id": "y"}],
            },
            {"role": "tool", "tool_call_id": "y", "text": "缺文件", "is_error": True},
            {"role": "tool", "tool_call_id": "x", "text": "目录列表"},
            {"role": "assistant", "text": "结论", "timestamp": 1800},
        ],
    )
    view = Transcript()

    def lines() -> list[str]:
        return view.render(s, 70, show_thinking=False, expand_tools=False)

    def toggle(title: str) -> None:
        assert view.toggle(next(i for i, row in enumerate(lines()) if title in row))

    assert "1.3s" in lines()[2] and "1 失败" in lines()[2]
    assert "查找中" not in "".join(lines()) and "read · 失败" in lines()[2]
    assert not any("Step" in line for line in lines())
    toggle("已完成")
    assert "查找中" in "".join(lines()) and "目录列表" not in "".join(lines())
    toggle("ls · 完成")
    toggle("思考")
    body = "".join(lines())
    assert "目录列表" in body and "缺文件" not in body and "思路" in body
    toggle("已完成")
    assert "思路" not in "".join(lines()) and "结论" in lines()[-1]


def test_live_step_folds_as_one_and_updates_without_reopening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("app.tui_render.time.time", lambda: 4.0)
    s = replace(
        _EMPTY,
        running=True,
        messages=[
            {"role": "user", "text": "检查", "timestamp": 1000},
            {
                "role": "assistant",
                "thinking": "旧内容\n检查目录",
                "tool_calls": [{"id": "a", "name": "ls"}, {"id": "b", "name": "read"}],
            },
            {"role": "tool", "tool_call_id": "a", "text": "列表"},
            {"role": "tool", "tool_call_id": "b", "text": "文件内容"},
        ],
        draft_thinking="第一行\n准备核对。再试一次",
        tool_progress=[{"name": "grep", "bytes": 17}],
    )
    view = Transcript()

    def lines() -> list[str]:
        return view.render(s, 88, show_thinking=False, expand_tools=False)

    rows = lines()
    assert rows[2].startswith("τ ▾ 进行中 · 2 步 · 3 次工具 · 3s")
    assert "Step 1" in rows[3] and "▸ 思考 · 检查目录" in rows[3]
    assert "│" in rows[4] and "│" in rows[5]
    assert "Step 2" in rows[6] and "思考中 · 再试一次" in rows[6]
    assert "生成参数" in rows[7] and "第一行" not in "".join(rows)
    assert view.toggle(6)
    assert "第一行" in "".join(lines())
    assert view.toggle(2)
    s = replace(s, draft_thinking="更新", tool_progress=[], draft="正在回答")
    assert lines()[2].startswith("τ ▸") and "更新" in lines()[2]
    assert len(lines()) == 5 and "正在回答" in lines()[-1]
    assert view.toggle(2) and "Step 2" in "".join(lines())
    s = replace(
        s,
        running=False,
        messages=[*s.messages, {"role": "assistant", "text": "结论", "timestamp": 5000}],
    )
    assert "已完成" in lines()[2] and "结论" in lines()[-1]


def test_open_live_thought_stays_with_its_step() -> None:
    view = Transcript()
    first = replace(_EMPTY, running=True, draft_thinking="旧详情\n旧预览")
    view.render(first, 80, show_thinking=False, expand_tools=False)
    assert view.toggle(1)
    second = replace(
        first,
        messages=[{"role": "assistant", "thinking": first.draft_thinking}],
        draft_thinking="新详情\n新预览",
    )
    rows = view.render(second, 80, show_thinking=False, expand_tools=False)
    text = "".join(rows)
    assert "旧详情" in text and "新预览" in text and "新详情" not in text


def test_untouched_process_closes_when_finished() -> None:
    s = replace(
        _EMPTY,
        running=True,
        messages=[
            {"role": "user", "text": "查看"},
            {
                "role": "assistant",
                "thinking": "先看文件",
                "tool_calls": [{"id": "a", "name": "ls"}],
            },
            {"role": "tool", "tool_call_id": "a", "text": "隐藏输出"},
        ],
    )
    view = Transcript()
    rows = view.render(s, 80, show_thinking=False, expand_tools=False)
    assert "Step 1" in rows[3] and "隐藏输出" not in "".join(rows)
    done = replace(s, running=False, messages=[*s.messages, {"role": "assistant", "text": "答案"}])
    rows = view.render(done, 80, show_thinking=False, expand_tools=False)
    assert len(rows) == 5 and "▸ 已完成" in rows[2] and "ls" in rows[2]
    assert "答案" in rows[-1]


def test_stream_markdown_reuses_completed_blocks_and_prior_turns() -> None:
    from app import tui_markdown, tui_render

    view = Transcript()
    s = replace(
        _EMPTY,
        running=True,
        messages=[
            {"role": "user", "text": "一"},
            {"role": "assistant", "text": "旧回答"},
            {"role": "user", "text": "二"},
        ],
        draft="## 结论\n\n```python\na = 1\n\nb = 2",
    )
    view.render(s, 60, show_thinking=False, expand_tools=False)
    with patch.object(tui_markdown, "markdown", wraps=tui_markdown.markdown) as block:
        updated = replace(s, draft=s.draft + "\n```\n\n**完成**")
        rows = view.render(updated, 60, show_thinking=False, expand_tools=False)
        assert all("结论" not in call.args[0] for call in block.call_args_list)
        text = _SGR.sub("", "\n".join(rows))
        assert "结论" in text and "b = 2" in text and "完成" in text and "```" not in text
    with patch.object(tui_render, "markdown", wraps=tui_render.markdown) as history:
        done = replace(
            s, running=False, messages=[*s.messages, {"role": "assistant", "text": updated.draft}]
        )
        view.render(done, 60, show_thinking=False, expand_tools=False)
        assert all(call.args[0] != "旧回答" for call in history.call_args_list)
        history.reset_mock()
        view.render(done, 60, show_thinking=True, expand_tools=True)
        history.assert_not_called()


@pytest.mark.parametrize("width", [8, 20, 60])
def test_stream_and_history_keep_same_lists_and_code(width: int) -> None:
    view = Transcript()
    text = "## 标题\n\n- 第一段\n- 第二段\n\n结束\n\n```python\nprint(123456789)\n\nprint(2)\n```"
    live = replace(_EMPTY, messages=[{"role": "user", "text": "查看"}], running=True)
    for end in (12, 28, len(text)):
        rows = view.render(
            replace(live, draft=text[:end]), width, show_thinking=False, expand_tools=False
        )
        streamed = [_SGR.sub("", line) for line in rows]
        assert all(cells(line) <= width for line in streamed)
    done = replace(_EMPTY, messages=[*live.messages, {"role": "assistant", "text": text}])
    rows = view.render(done, width, show_thinking=False, expand_tools=False)
    assert streamed == [_SGR.sub("", line) for line in rows]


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


def test_alignment_stays_visible_with_process_folded() -> None:
    snapshot = replace(
        _EMPTY,
        messages=[
            {"role": "user", "text": "排查"},
            {"role": "assistant", "alignment": True, "text": "你想定位错误", "thinking": "分析"},
            {"role": "assistant", "text": "具体过程"},
            {"role": "assistant", "text": "最终正文"},
        ],
    )
    text = _view(snapshot)
    assert text.index("你想定位错误") < text.index("最终正文")
    assert "▸ 已完成" in text and "分析" not in text
    assert _view(snapshot, thinking=True).count("你想定位错误") == 1


def test_process_folds_intermediate_prose_and_keeps_answer_visible() -> None:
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
    assert _SGR.sub("", rows[0]).startswith("τ ▸ 已完成")
    text = "\n".join(rows)
    assert text.count("τ") == 1 and "中间正文" not in text and "最终正文" in text
    assert "第一段" not in text and "目录内容" not in text
    thinking = "".join(view.render(snapshot, 80, show_thinking=True, expand_tools=False))
    assert thinking.index("第一段") < thinking.index("ls") < thinking.index("第二段")
    assert "目录内容" not in thinking
    tools = "".join(view.render(snapshot, 80, show_thinking=False, expand_tools=True))
    assert "目录内容" in tools and "思考 · 第二段" in tools


def test_live_rows_and_logo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    live = replace(_EMPTY, running=True, draft_thinking="思考内容\n下一行")
    summary = _view(live)
    assert "思考中 · 下一行" in summary and "思考内容" not in summary
    assert "下一行" in _view(live, thinking=True)
    progress = replace(
        live, tool_progress=[{"name": "read", "bytes": 12}, {"name": "ls", "bytes": 8}]
    )
    opened = _view(progress, thinking=True, tools=True)
    assert "read" in opened and "ls" in opened
    assert "正文" in _view(replace(progress, draft="正文"))
    assert _view(replace(live, pending={"question": "?"})) == "?"
    narrow = Transcript().render(progress, 8, show_thinking=False, expand_tools=False)
    assert all(cells(row) <= 8 for row in narrow)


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
    assert "timeout" not in "".join(first) and "思考 · 上一步思考" in "".join(first)
    second = replace(original, draft="草稿 B", pending=None)
    live = "".join(view.render(second, 80, show_thinking=False, expand_tools=False))
    assert "草稿 B" in live and "草稿 A" not in live and "确认吗" not in live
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
