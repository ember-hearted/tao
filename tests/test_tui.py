from __future__ import annotations

import base64
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from app.client import Client, ClientError, Row, Snapshot, Turn
from app.main import main
from app.tui import _Screen, run_tui
from app.tui_cells import cells

IDLE = Snapshot(
    session_id="existing",
    cwd="/project",
    model="demo",
    running=False,
    turn_id="",
    messages=[],
    draft="",
    pending=None,
    tasks=[],
    error="",
)


def test_retry_status_refreshes_without_history_revision() -> None:
    client = Client()
    row: Row = {
        "session_id": "s",
        "cwd": ".",
        "model": "test",
        "running": True,
        "revision": "1",
        "turn_id": "turn",
        "messages": [],
        "tasks": [],
        "draft": "",
        "issue": {"phase": "retrying", "description": "请求超时。2 秒后重试 (1/2)"},
    }
    with patch.object(client, "_call", return_value=row):
        first = client.snapshot()
        screen = _Screen(first)
        assert screen.frame(80, 12).count("请求超时。2 秒后重试 (1/2)") == 1
        assert "(1/2)" in screen.frame(20, 12)
        row.pop("issue")
        row["messages"] = None
        screen.update(client.snapshot(first))
        frame = screen.frame(80, 12)
        assert "执行中" in frame and "重试" not in frame


class Service(Client):
    def __init__(self, current: Snapshot = IDLE) -> None:
        self.current = current
        self.actions: list[tuple[str, ...]] = []

    def snapshot(self, previous: Snapshot | None = None) -> Snapshot:
        return self.current

    def sessions(self) -> list[Row]:
        return [{"id": "existing", "title": "之前的对话"}]

    def new(self) -> Snapshot:
        self.current = replace(IDLE, session_id="next")
        return self.current

    def load(self, session_id: str) -> Snapshot:
        assert session_id == "existing"
        self.current = IDLE
        return self.current

    def rewind(self, session_id: str, entry_id: str) -> Snapshot:
        assert session_id == "existing"
        self.actions.append(("rewind", session_id, entry_id))
        index = next(
            (i for i, row in enumerate(self.current.messages) if row.get("entry_id") == entry_id),
            len(self.current.messages),
        )
        self.current = replace(self.current, messages=self.current.messages[:index])
        return self.current

    def start(self, session_id: str, text: str, **attachments: object) -> Turn:
        assert not attachments
        if self.current.running:
            raise ClientError("正在运行")
        self.actions.append(("send", session_id, text))
        self.current = replace(self.current, running=True, turn_id="turn", draft="正在回答")
        return Turn(session_id, "turn", 1, None)

    def cancel(self, session_id: str, turn_id: str) -> None:
        self.actions.append(("cancel", session_id, turn_id))
        self.current = replace(self.current, running=False)

    def respond(
        self, session_id: str, request_id: str, action: str, answer: str | None = None
    ) -> None:
        self.actions.append((action, session_id, request_id, answer or ""))
        self.current = replace(self.current, pending=None)


class Terminal(StringIO):
    def isatty(self) -> bool:
        return True


def run(service: Service | list[str], *chunks: str) -> str:
    terminal = Terminal()
    read = iter(chunks)

    @contextmanager
    def keyboard() -> Generator[Callable[[], str]]:
        yield lambda: next(read)

    with (
        patch("app.tui.sys.stdin", terminal),
        patch("app.tui.sys.stdout", terminal),
        patch("app.tui._keyboard", keyboard),
    ):
        code = main(service) if isinstance(service, list) else run_tui(service)
        assert code == 0
    output = terminal.getvalue()
    assert output.startswith("\x1b[?1049h")
    assert output.endswith("\x1b[?1049l")
    return output


def test_copy_last_reply_from_history_without_answering_pending_question() -> None:
    reply = "中文回复\n    code\n"
    service = Service(
        replace(
            IDLE,
            messages=[
                {"role": "assistant", "text": "旧回复"},
                {"role": "assistant", "text": reply},
                {"role": "user", "text": "追问"},
                {"role": "assistant", "text": " ", "thinking": "分析中"},
                {"role": "tool", "text": "工具结果"},
            ],
            running=True,
            draft="未完成",
            pending={"request_id": "q", "kind": "question", "question": "颜色"},
        )
    )
    output = run(service, "/copy\r", "\x04")
    assert not service.actions
    (payload,) = re.findall(r"\x1b\]52;c;([^\x07]+)\x07", output)
    assert base64.b64decode(payload, validate=True).decode() == reply


def test_copy_completion_and_empty_session() -> None:
    service = Service()
    output = run(service, "/cop\t\r", "\x04")
    assert not service.actions
    assert "暂无可复制的助手回复" in output
    assert "\x1b]52;" not in output


def test_standalone_tui_uses_launch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "project one"
    second = tmp_path / "project two"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(first)
    output = run([], "/new\r", "/sessions\r", "\x04")
    assert str(first.resolve()) in output
    session_id = re.findall(r"[0-9a-f]{32}", output)[-1]
    monkeypatch.chdir(second)
    output = run(["tui"], "/sessions\r", "/load missing\r", "\x04")
    assert str(second.resolve()) in output
    assert "找不到此工作区的会话" in output
    assert session_id not in output
    monkeypatch.chdir(first)
    assert session_id in run(["tui", "--continue"], "/session\r", "\x04")


def test_standalone_tui_starts_separately_from_existing_empty_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "160")
    original = run(["tui"], "/new\r", "/session\r", "\x04")
    session_id = re.findall(r"[0-9a-f]{32}", original)[-1]
    assert session_id not in run([], "/session\r", "\x04")
    assert session_id in run(["tui", "--continue"], "/session\r", "\x04")


def test_edit_chinese_paste_and_detach_leaves_turn_running() -> None:
    service = Service()
    output = run(
        service,
        "你!",
        "\x1b[",
        "D好",
        "\x1b[F",
        "\x1b[200~ 第一行\r\n",
        "第二行\x1b[201~",
        "\r",
        "\x04",
    )
    assert service.actions == [("send", "existing", "你好! 第一行\n第二行")]
    assert "正在回答" in output and service.current.running


def test_cancel_and_change_active_session() -> None:
    service = Service()
    output = run(
        service, "/new\r", "任务\r", "输入草稿\r", "\x03", "/sessions\r", "/load 1\r", "/quit\r"
    )
    assert "正在运行" in output and "之前的对话" in output
    assert service.current.session_id == "existing"
    assert service.actions == [("send", "next", "任务"), ("cancel", "next", "turn")]


def test_approval_needs_explicit_answer_and_current_request() -> None:
    service = Service(
        replace(
            IDLE,
            running=True,
            pending={
                "request_id": "old",
                "kind": "approval",
                "tool": "write",
                "arguments": {"path": "doc.md"},
            },
        )
    )
    output = run(service, "确认\r", "\x15", "/deny\r", "/allow\r", "\x04")
    assert "待审批" in output and "doc.md" in output
    assert service.actions == [("deny", "existing", "old", "")]
    screen = _Screen(replace(IDLE, pending={"request_id": "a", "kind": "approval"}))
    for key in "/allow":
        screen.key(service, key, 10)
    screen.update(replace(IDLE, pending={"request_id": "b", "kind": "approval"}))
    screen.key(service, "\r", 10)
    assert len(service.actions) == 1
    for key in "/allow\r":
        screen.key(service, key, 10)
    assert service.actions[-1] == ("allow_once", "existing", "b", "")


def test_answer_by_number_custom_text_and_skip() -> None:
    question: Row = {
        "request_id": "q",
        "kind": "question",
        "question": "颜色",
        "options": ["红", "蓝"],
        "recommended": "蓝",
    }
    service = Service(replace(IDLE, running=True, pending=question))
    output = run(service, "2\r", "\x04")
    assert "2. 蓝 [推荐]" in output and "直接输入其他内容作为自定义回答" in output
    assert service.actions == [("answer", "existing", "q", "蓝")]
    service.current = replace(service.current, pending=question)
    run(service, "绿色\r", "\x04")
    assert service.actions[-1] == ("answer", "existing", "q", "绿色")
    service.current = replace(service.current, pending=question)
    run(service, "/skip\r", "\x04")
    assert service.actions[-1] == ("skip", "existing", "q", "")


def test_pending_choices_below_editor_and_explicit_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    pending: Row = {"kind": "approval", "request_id": "a", "tool": "read", "arguments": {}}
    service = Service(replace(IDLE, running=True, pending=pending))
    screen = _Screen(service.current)
    rows, _ = screen.layout(72, 14)
    assert rows.index(" ") < next(i for i, row in enumerate(rows) if "/allow" in row)
    screen.key(service, "\r", 14)
    assert not service.actions
    screen.key(service, "down", 14)
    screen.key(service, "down", 14)
    assert "> 仅允许本次" in screen.frame(72, 14)
    screen.key(service, "\r", 14)
    assert service.actions == [("allow_once", "existing", "a", "")]

    question: Row = {
        "kind": "question",
        "request_id": "q",
        "question": "选哪项?",
        "options": ["/skip", "乙"],
    }
    screen.update(replace(IDLE, pending=question))
    rows, _ = screen.layout(72, 14)
    assert rows.index(" ") < next(i for i, row in enumerate(rows) if "2. 乙" in row)
    screen.key(service, "down", 14)
    screen.key(service, "\r", 14)
    assert service.actions[-1] == ("answer", "existing", "q", "/skip")


def test_hidden_approval_never_confirms_and_long_answers_are_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    pending: Row = {"kind": "approval", "request_id": "a", "tool": "read", "arguments": {}}
    service = Service(replace(IDLE, running=True, pending=pending))
    screen = _Screen(service.current)
    for key in ("up", "\r"):
        screen.layout(8, 4)
        screen.key(service, key, 4)
    assert not service.actions
    question: Row = {
        "kind": "question",
        "request_id": "q",
        "question": "选哪项?",
        "options": ["这是一个很长的选项, 结尾是甲", "这是一个很长的选项, 结尾是乙"],
    }
    screen.update(replace(IDLE, pending=question))
    screen.key(service, "down", 14)
    rows, _ = screen.layout(18, 14)
    assert "甲" in "".join(rows) and len(rows) == 14
    screen.key(service, "down", 14)
    rows, _ = screen.layout(18, 14)
    assert "乙" in "".join(rows) and len(rows) == 14


def test_double_interrupt_and_editor_preservation() -> None:
    service = Service(replace(IDLE, running=True, turn_id="t"))
    screen = _Screen(service.current)
    screen.editor.set_text("草稿")
    with patch("app.tui.time.monotonic", return_value=10):
        assert screen.key(service, "\x03", 12)
        assert service.actions == [("cancel", "existing", "t")]
        assert screen.editor.text == "" and "再按" in screen.frame(80, 12)
        assert screen.key(service, "", 12)
        assert not screen.key(service, "\x03", 12)
    assert screen.key(service, "up", 12) and screen.editor.text == "草稿"
    screen = _Screen(IDLE)
    for now, key in [(1, "\x03"), (4, "\x03"), (4.1, "字"), (4.2, "\x03")]:
        with patch("app.tui.time.monotonic", return_value=now):
            assert screen.key(service, key, 12)
    assert screen.editor.text == ""


@pytest.mark.parametrize("queued", [False, True])
def test_escape_interrupts_running_turn_and_keeps_draft(queued: bool) -> None:
    from app.tui_media import image_attachment

    service = Service(
        replace(
            IDLE,
            running=True,
            turn_id="current",
            queued=[{"id": "q", "text": "接着做"}] if queued else [],
        )
    )
    screen = _Screen(service.current)
    screen.editor.attach(image_attachment(b"GIF89a"))
    screen.key(service, "paste:草稿", 12)
    with patch.object(service, "take") as take:
        assert screen.key(service, "\x1b", 12)
        take.assert_not_called()
    assert service.actions == [("cancel", "existing", "current")]
    assert "已请求中止" in screen.frame(80, 12)
    screen.update(replace(IDLE, running=True, turn_id="next") if queued else service.current)
    frame = screen.frame(80, 12)
    assert "[Image #1]草稿" in frame
    assert "已请求中止" not in frame and "再按 Esc" not in frame


def test_mouse_wheel_scrolls_without_editing_or_selecting_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINES", "16")
    messages: list[Row] = [{"role": "assistant", "text": "行\n" * 40}]
    service = Interactive(replace(IDLE, messages=messages))
    output = run(
        service,
        "上一条\r草稿",
        "\x1b[<64;1;",
        "2M",
        "\x1b[<65;1;2M\x1b[<0;1;2m\r",
        "\x1b[A\r\x04",
    )
    assert service.requests == [("existing", "上一条"), ("existing", "草稿"), ("existing", "草稿")]
    assert "回底" in output
    for mode in (1000, 1006):
        assert (
            output.index(f"\x1b[?{mode}h") < output.index("草稿") < output.index(f"\x1b[?{mode}l")
        )


def test_file_picker_and_paste_keep_attachments_scoped_to_draft(tmp_path: Path) -> None:
    from app.tui_media import image_attachment

    service = Service()
    screen = _Screen(IDLE)
    file = tmp_path / "示例 文本.txt"
    file.write_bytes(b"abc")
    screen.editor.set_text("前文@file后文")
    screen.editor.cursor = 7
    assert "选择本地文件" in screen.frame(80, 16)
    with patch("app.tui.pick_file", side_effect=[None, file]) as pick:
        screen.key(service, "\r", 16)
        assert screen.editor.text == "前文@file后文" and not service.actions
        screen.key(service, "\t", 16)
        pick.assert_called_with(Path(IDLE.cwd))
    assert screen.editor.text == "前文后文" and screen.editor.cursor == 2
    image = image_attachment(b"GIF89a")
    with patch("app.tui.clipboard_image", return_value=image) as clipboard:
        screen.key(service, "\x16", 16)
        screen.update(replace(IDLE, session_id="other"))
        assert not screen.editor.attachments
        screen.update(replace(IDLE, pending={"kind": "approval", "request_id": "a"}))
        screen.key(service, "\x16", 16)
        clipboard.assert_called_once()
        assert not screen.editor.attachments
        screen.update(IDLE)
    assert "附件 2" in screen.frame(80, 16) and file.name in screen.frame(80, 16)
    with patch.object(
        service, "start", side_effect=[ClientError("拒绝"), Turn("existing", "turn", 1, None)]
    ) as send:
        screen.key(service, "\r", 16)
        assert "拒绝" in screen.frame(80, 16) and len(screen.editor.attachments) == 2
        screen.key(service, "\r", 16)
        send.assert_called_with(
            "existing",
            "前文后文",
            images=[image.payload()],
            files=[{"name": file.name, "data": "YWJj"}],
        )
        assert not screen.editor.attachments and not screen.editor.text


def test_clipboard_only_and_remove() -> None:
    from app.tui_media import image_attachment

    screen = _Screen(IDLE)
    service = Service()
    with patch("app.tui.clipboard_image", return_value=image_attachment(b"GIF89a")):
        for _ in range(5):
            screen.key(service, "\x16", 16)
    assert "最多 4" in screen.frame(80, 16)
    screen.key(service, "\x18", 16)
    with patch.object(service, "start", return_value=Turn("existing", "turn", 1, None)) as send:
        screen.key(service, "\r", 16)
        assert send.call_args.args == ("existing", "") and len(send.call_args.kwargs["images"]) == 3


def test_footer_branch_and_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    screen = _Screen(
        replace(IDLE, stats={"context_tokens": 1500, "context_window": 6000}), branch="topic/中文"
    )
    rows, _ = screen.layout(100, 20)
    assert "/project  ▸ ⎇ topic/中文" in rows[-2]
    assert rows[-1].startswith("上下文 25%") and "1,500" not in rows[-1]
    screen.editor.set_text("/session")
    screen.key(Service(), "\r", 20)
    assert "1,500/6,000" in screen.frame(100, 20)


def test_native_selection_and_help_toggle() -> None:
    output = run(Service(), "\x1bOQ", "草稿\x1f", "\x1f\x1b[12~", "\x04")
    for mode in (1000, 1006):
        assert re.findall(rf"\x1b\[\?{mode}([hl])", output) == list("hlhl")
    assert "/resume" in output and "Ctrl+/" in output


@pytest.mark.parametrize(
    "command", ["/help", "/hotkeys", "/commands", "/session", "/sessions", "/tasks"]
)
def test_info_below_editor(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    screen = _Screen(replace(IDLE, messages=[{"role": "assistant", "text": "历史"}]))
    service = Service()
    screen.editor.set_text(command)
    screen.key(service, "\r", 18)
    rows, _ = screen.layout(72, 18)
    top = rows.index(" ")
    assert [r.strip() for r in rows[: top - 1] if r.strip()] == ["τ 历史"]
    assert 1 <= len(rows[top + 2 : -2]) <= 5
    if command in ("/commands", "/help"):
        screen.key(service, "page-down", 18)
        assert screen.layout(72, 18)[0][top + 2 : -2] != rows[top + 2 : -2]
    screen.key(service, "\x1b", 18)
    assert screen.layout(72, 18)[0][-4] == " "
    assert not service.actions


def test_settings_switch_value_in_place() -> None:
    service = Interactive()
    screen = _Screen(IDLE)
    with patch.object(
        service,
        "start",
        side_effect=[
            Turn("existing", "", 0, "sandbox: 关"),
            Turn("existing", "", 0, "sandbox: 开"),
            Turn("existing", "", 0, "sandbox: 关"),
        ],
    ) as start:
        for key in ("paste:/settings", "\r", "paste:sandbox", "right", "left"):
            screen.key(service, key, 16)
        assert [call.args[1] for call in start.call_args_list] == [
            "/settings",
            "/settings sandbox on",
            "/settings sandbox off",
        ]
        assert "> 执行沙箱" in screen.frame(80, 16) and "sandbox: 关" in screen.frame(80, 16)


def test_space_completes_highlighted_slash_without_sending() -> None:
    service = Interactive()
    screen = _Screen(IDLE)
    for key in ("/", "down", " "):
        screen.key(service, key, 16)
    assert screen.editor.text == "/commands " and not service.requests
    screen.editor.set_text("/setti")
    screen.key(service, "\x1b", 16)
    screen.key(service, " ", 16)
    assert screen.editor.text == "/setti "


def test_settings_choices_and_slash_navigation() -> None:
    service = Interactive()
    screen = _Screen(IDLE)
    for key in ("paste:/setti", "\r", "paste:sandbox"):
        screen.key(service, key, 16)
    assert "> 执行沙箱" in screen.frame(80, 16)
    assert "完成" not in screen.frame(80, 16)
    for key in ("\r", "paste:on", "\r"):
        screen.key(service, key, 16)
    assert service.requests == [("existing", "/settings"), ("existing", "/settings sandbox on")]
    rows, _ = screen.layout(80, 16)
    assert "sandbox: on" in rows[-5] and "sandbox: on" not in "".join(rows[:-5])


def test_viewport_scroll_tasks_and_terminal_escape_filter() -> None:
    snapshot = replace(
        IDLE,
        messages=[
            {"role": "user", "text": "开始"},
            {"role": "assistant", "text": "\x1b]52;c;bad\x07\n\x1b[2J\na\nb"},
            {"role": "tool", "name": "read", "is_error": False},
        ],
        tasks=[
            {"id": "goal"},
            {"id": "a", "parent_id": "goal", "status": "completed"},
            {"id": "b"},
        ],
    )
    screen = _Screen(snapshot)
    frame = screen.frame(50, 10)
    assert frame.count("开始") == 1 and "任务 1/2" in frame
    assert "1 次工具" in screen.frame(60, 20)
    screen.key(Service(), "\x0f", 10)
    assert "read · 完成" in screen.frame(60, 20)
    screen.key(Service(), "page-up", 10)
    frame = screen.frame(50, 10)
    assert (
        "开始" in frame
        and "\x1b]52" not in frame
        and "\x07" not in frame
        and "\x1b[2J" not in frame
    )
    screen.key(Service(), "\x1b", 10)
    screen.key(Service(), "你", 10)
    rows, cursor = screen.layout(50, 10)
    assert cursor == f"\x1b[{rows.index(' 你') + 1};4H"


def test_sticky_prompt_tracks_turn_and_both_jump_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(
        replace(
            IDLE,
            messages=[
                {"role": "user", "text": "第一问"},
                {"role": "assistant", "text": "第一答\n" * 24},
                {"role": "user", "text": "第二问\n还有要求"},
                {"role": "user", "text": "source=subagent name=x status=done\n\n内部结果"},
                {"role": "assistant", "text": "第二答\n" * 22 + "结束"},
            ],
        )
    )
    screen = _Screen(service.current)
    screen.editor.set_text("保留输入")

    def rows() -> list[str]:
        return screen.layout(60, 15)[0]

    assert "第二问" in rows()[0] and "Ctrl+Home" in rows()[0] and "结束" in rows()[-6]
    for jump in ("click:3:1", "ctrl-home"):
        screen.key(service, jump, 15)
        assert rows()[0].startswith(" > 第二问") and "还有要求" in rows()[1]
        assert "回底" in rows()[-5]
        screen.key(service, "page-up", 15)
        assert "第一问" in rows()[0]
        screen.key(service, "click:5:11", 15)
        assert "结束" in rows()[-6] and "回底" not in rows()[-5]
    assert screen.editor.text == "保留输入" and not service.requests
    monkeypatch.setenv("LINES", "15")
    monkeypatch.setenv("COLUMNS", "61")
    output = run(service, "\x1b[<0;55;1M\x1b[<0;55;1m", "\x1b[<0;16;11M", "\x04")
    assert "[Ctrl+Home]" in output and "[↓ 回底 Ctrl+End]" in output
    assert output.count("结束") == 2


def test_injections_expand_independently_and_stay_in_view() -> None:
    reminder = (
        '<system-reminder kind="project-context">\n' + "内部说明\n" * 50 + "</system-reminder>"
    )
    service = Interactive(
        replace(
            IDLE,
            messages=[
                {"role": "user", "text": reminder},
                {"role": "user", "text": "/demo 我的要求", "skill_body": "技能正文\n第二行"},
                {"role": "tool", "name": "skill", "text": "工具正文\n详情"},
            ],
        )
    )
    screen = _Screen(service.current)
    frame = screen.frame(70, 18)
    assert "project-context" in frame and "/demo 我的要求" in frame
    assert "内部说明" not in frame and "技能正文" not in frame and "工具正文" not in frame
    screen.key(service, "click:4:1", 18)
    assert "内部说明" in screen.frame(70, 18) and "project-context" in screen.layout(70, 18)[0][0]
    screen.key(service, "click:4:1", 18)
    assert "内部说明" not in screen.frame(70, 18)
    rows = screen.layout(70, 18)[0]
    skill_row = next(i for i, line in enumerate(rows, 1) if "技能" in line)
    screen.key(service, f"click:4:{skill_row}", 18)
    frame = screen.frame(70, 18)
    assert "技能正文" in frame and "内部说明" not in frame and "工具正文" not in frame
    screen.key(service, "\x0f", 18)
    frame = screen.frame(70, 18)
    assert "技能正文" in frame and "工具正文" in frame and "我的要求" in frame


def test_stream_body_scrolls_and_scrollback_stays_put(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    messages: list[Row] = [{"role": "assistant", "text": f"历史{i}"} for i in range(20)]
    s = replace(IDLE, messages=messages, running=True, draft_thinking="推理")
    screen = _Screen(s)
    service = Service(s)
    rows, _ = screen.layout(50, 14)
    assert "思考中 · 推理" in rows[-6] and "Step 1" in rows[-6]
    screen.key(service, "\x14", 14)
    assert "推理" in screen.layout(50, 14)[0][-6]
    screen.key(service, "page-up", 14)
    earlier = screen.layout(50, 14)[0]
    screen.update(replace(s, draft="前文\n" * 200 + "最新内容"))
    live, _ = screen.layout(50, 14)
    assert live[:9] == earlier[:9] and "最新内容" not in "".join(live)
    assert "回底" in live[-5]
    screen.key(service, "ctrl-end", 14)
    assert "最新内容" in screen.layout(50, 14)[0][-6]
    screen.key(service, "page-up", 14)
    assert "前文" in screen.frame(50, 14) and "最新内容" not in screen.frame(50, 14)
    for _ in range(25):
        screen.key(service, "page-up", 14)
    earlier = screen.layout(50, 14)[0]
    assert "历史" in "".join(earlier)
    screen.update(
        replace(IDLE, messages=[*messages, {"role": "assistant", "text": "最终正文\n" * 20}])
    )
    assert screen.layout(50, 14)[0][:8] == earlier[:8]
    screen.key(service, "ctrl-end", 14)
    final, _ = screen.layout(50, 14)
    assert "最终正文" in final[-6] and "最新内容" not in "".join(final) and "回底" not in final[-5]


def test_reflow_keeps_reading_position_in_second_turn() -> None:
    s = replace(
        IDLE,
        messages=[
            {"role": "user", "text": "第一问"},
            {"role": "assistant", "tool_calls": [{"id": "a", "name": "read"}]},
            {"role": "tool", "tool_call_id": "a", "text": "日志\n" * 80},
            {"role": "assistant", "text": "第一答"},
            {"role": "user", "text": "第二问"},
            {
                "role": "assistant",
                "thinking": "过程\n" * 30,
                "text": "\n".join(f"第二答{i} 后续内容很长很长" for i in range(36)),
            },
        ],
    )
    screen = _Screen(s)
    service = Service(s)
    screen.layout(60, 16)
    screen.key(service, "page-up", 16)
    before = screen.layout(60, 16)[0]
    assert "第二问" in before[0] and "第二答" in before[1]
    for key in ("\x0f", "\x14", "\x0f", "\x14"):
        screen.key(service, key, 16)
        assert screen.layout(60, 16)[0][:11] == before[:11]
    assert before[1].split()[0] in screen.layout(20, 16)[0][1]


def test_recall_search_jump_and_insert_without_sending() -> None:
    s = replace(
        IDLE,
        messages=[
            {
                "role": "user",
                "text": '<system-reminder kind="test">隐藏内容</system-reminder>第一问',
            },
            {"role": "assistant", "text": "第一答\n第二行"},
            {"role": "user", "text": "source=subagent name=x\n内部结果"},
            {"role": "user", "text": "第二问"},
            {"role": "assistant", "text": "尾部\n" * 30},
        ],
    )
    service = Interactive(s)
    screen = _Screen(s)
    screen.editor.set_text("原草稿")
    screen.layout(72, 18)
    for action in ("\r", "\x19", "\x11"):
        screen.key(service, "\x12", 18)
        assert screen.menu and len(screen.menu.choices) == 2
        screen.key(service, "paste:第一", 18)
        assert "隐藏内容" not in screen.frame(72, 18)
        screen.key(service, action, 18)
        assert re.sub(r"\x1b\[[0-9;]*m", "", screen.layout(72, 18)[0][0]).strip() == "> 第一问"
    assert screen.editor.text == "原草稿\n第一问\n> 第一答\n> 第二行\n"
    assert not service.requests
    screen.update(replace(s, pending={"kind": "approval", "request_id": "a"}))
    screen.key(service, "\x12", 18)
    assert screen.menu is None and not screen.editor.text


def test_keyboard_can_expand_one_tool_without_mouse() -> None:
    s = replace(
        IDLE,
        messages=[
            {"role": "user", "text": "查看"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "a", "name": "read"}, {"id": "b", "name": "ls"}],
            },
            {"role": "tool", "tool_call_id": "a", "text": "文件内容"},
            {"role": "tool", "tool_call_id": "b", "text": "目录内容"},
            {"role": "assistant", "text": "完成了"},
        ],
    )
    screen = _Screen(s)
    service = Interactive(s)
    screen.layout(70, 16)
    for key in ("\x07", "\r", "\x07", "paste:read", "\r"):
        screen.key(service, key, 16)
        screen.layout(70, 16)
    frame = screen.frame(70, 16)
    assert "文件内容" in frame and "目录内容" not in frame and "完成了" in frame
    assert not service.requests


def test_thinking_toggle_preserves_individually_opened_tool() -> None:
    s = replace(
        IDLE,
        messages=[
            {"role": "user", "text": "检查"},
            {
                "role": "assistant",
                "thinking": "详细内容\n分析过程",
                "tool_calls": [{"id": "r", "name": "read"}],
            },
            {"role": "tool", "tool_call_id": "r", "text": "文件内容"},
            {"role": "assistant", "text": "结论"},
        ],
    )
    screen = _Screen(s)
    service = Service(s)
    for label in ("已完成", "read · 完成"):
        rows = screen.layout(70, 18)[0]
        row = next(i for i, line in enumerate(rows, 1) if label in line)
        screen.key(service, f"click:3:{row}", 18)
    assert "文件内容" in screen.frame(70, 18)
    for show in (True, False):
        screen.key(service, "\x14", 18)
        frame = screen.frame(70, 18)
        assert "文件内容" in frame and ("详细内容" in frame) == show
        assert "分析过程" in frame


def test_long_process_keeps_clickable_header_below_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    messages: list[Row] = [{"role": "user", "text": "长任务"}]
    messages.extend({"role": "assistant", "thinking": f"检查 {i}"} for i in range(18))
    service = Interactive(replace(IDLE, running=True, messages=messages))
    screen = _Screen(service.current)
    rows = screen.layout(60, 14)[0]
    assert "Ctrl+Home" in rows[0] and "▾ 进行中 · 18 步" in rows[1]
    assert "Step 18" in rows[8]
    screen.key(service, "click:12:2", 14)
    rows = screen.layout(60, 14)[0]
    assert "▸ 进行中" in rows[2] and "Step" not in "".join(rows)
    screen.key(service, "click:12:3", 14)
    assert "Step 1 " in screen.frame(60, 14)


def test_click_live_process_and_thought_previews(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(replace(IDLE, running=True, draft_thinking="详情\n最新进度"))
    screen = _Screen(service.current)
    screen.editor.set_text("草稿")
    assert "最新进度" in screen.layout(60, 15)[0][1]
    for row, visible in [(2, True), (1, False), (1, True), (2, False)]:
        screen.key(service, f"click:22:{row}", 15)
        assert ("详情" in "".join(screen.layout(60, 15)[0][:8])) == visible
    assert screen.editor.text == "草稿" and not service.requests


def test_live_tool_preview_follows_outstanding_calls() -> None:
    s = replace(
        IDLE,
        running=True,
        messages=[
            {
                "role": "assistant",
                "tool_calls": [{"id": "x", "name": "ls"}, {"id": "y", "name": "read"}],
            },
            {"role": "tool", "tool_call_id": "y", "name": "read"},
        ],
    )
    screen = _Screen(s)
    assert "ls · 执行中" in screen.frame(60, 13)
    assert screen.frame(60, 13).count("Ctrl+O") <= 1
    screen.update(replace(s, tool_progress=[{"name": "\x1b[2Jread", "bytes": 32}]))
    progress = next(row for row in screen.layout(60, 13)[0] if "生成参数" in row)
    assert "read" in progress and "32 B" in progress and "\x1b[2J" not in progress
    screen.update(
        replace(s, messages=[*s.messages, {"role": "tool", "tool_call_id": "x", "name": "ls"}])
    )
    assert "ls · 执行中" not in screen.frame(60, 13)
    for height in range(3, 13):
        screen.update(replace(s, draft="\x1b[2J中文" * 1000))
        rows, _ = screen.layout(8, height)
        assert len(rows) == height
        assert all(cells(re.sub(r"\x1b\[[0-9;]*m", "", row)) <= 8 for row in rows)


def test_noninteractive_rejected_before_network() -> None:
    with patch("app.tui.sys.stdin", StringIO()), patch("app.tui.sys.stderr", StringIO()) as err:
        assert run_tui(Client()) == 2
        assert "交互式终端" in err.getvalue()


class Interactive(Service):
    def __init__(self, current: Snapshot = IDLE) -> None:
        super().__init__(current)
        self.requests: list[tuple[str, ...]] = []

    def start(self, session_id: str, text: str, **attachments: object) -> Turn:
        assert not attachments
        self.requests.append((session_id, text))
        return Turn(session_id, "", 0, "完成")

    def models(self, session_id: str) -> list[str]:
        return ["local/a", "local/b"]

    def quick_actions(self, session_id: str) -> list[Row]:
        return [{"id": "check", "label": "校验", "kind": "switch", "active": True}]

    def action(self, session_id: str, ident: str, enabled: bool | None = None) -> Row:
        self.requests.append((session_id, ident))
        return {
            "output": "已准备",
            "send": [
                {"text": "文本", "display": "校验"},
                {"text": "下一行", "display": "校验"},
            ],
        }

    def fork(self, session_id: str, entry_id: str) -> Snapshot:
        self.requests.append((session_id, entry_id))
        return replace(IDLE, session_id="branch")

    def compact(self, session_id: str) -> None:
        self.requests.append(("compact", session_id))

    def steer(
        self, session_id: str, turn_id: str, text: str, *, images: list[Row] | None = None
    ) -> None:
        assert not images
        self.requests.append((session_id, turn_id, text))

    def queue(
        self, session_id: str, turn_id: str, ident: str, action: str, text: str | None = None
    ) -> None:
        self.requests.append((session_id, turn_id, ident, action, text or ""))


def test_completions_quick_action_and_multiline_submission() -> None:
    service = Interactive(
        replace(
            IDLE,
            commands=[
                {"name": "/model", "kind": "skill"},
                {"name": "ping", "kind": "extension"},
                {"name": "/help", "kind": "builtin"},
            ],
        )
    )
    output = run(
        service,
        "请用/skill:mo\t测试\r",
        "/cmd pi\t参数\r",
        "第一行\x1b[13;2u下一行\n继续\r",
        "/actions\r",
        "\r",
        "\x04",
    )
    assert "校验 开" in output and "已准备" in output and "下一行" in output
    assert service.requests == [
        ("existing", "请用/skill:model 测试"),
        ("existing", "/cmd ping 参数"),
        ("existing", "第一行\n下一行\n继续"),
        ("existing", "check"),
    ]


def test_selectors_filter_keep_draft_and_submit_only_on_enter() -> None:
    service = Interactive(replace(IDLE, thinking="medium", running=True, can_steer=True))
    screen = _Screen(service.current)
    for key in ("paste:草稿", "\x0c", "b", "\r", "backtab", "\x0c", "z", "\r"):
        screen.key(service, key, 8)
    assert "没有匹配项" in screen.frame(60, 8)
    screen.key(service, "\x1b", 8)
    assert screen.editor.text == "草稿"
    assert service.requests == [
        ("existing", "/settings model local/b"),
        ("existing", "/settings thinking high"),
    ]
    screen.editor.set_text("/thinking")
    for key in ("\r", "up", "\r"):
        screen.key(service, key, 8)
    assert service.requests[-1] == ("existing", "/settings thinking low")


def test_approval_picker_lists_primary_modes_and_hides_legacy_values() -> None:
    service = Interactive(
        replace(IDLE, approval="ask", auto_review=True, running=True, can_steer=True)
    )
    screen = _Screen(service.current)
    screen._submit(service, "/approval")
    frame = screen.frame(90, 12)
    for mode in ("read-only", "workspace-write", "bypass", "auto-review", "> ask"):
        assert mode in frame
    assert "工作区放行" in frame and "高危" in frame
    assert "full-access" not in frame and "danger-full-access" not in frame
    assert "实验" not in frame and "兼容" not in frame
    for key in ("up", "\r"):
        screen.key(service, key, 12)
    assert service.requests == [("existing", "/settings approval auto-review")]


def test_approval_picker_distinguishes_inherited_and_explicit_workspace_write() -> None:
    snapshot = replace(
        IDLE,
        approval="workspace-write",
        session_approval="workspace-write",
        workspace_approval="inherit",
        default_approval="workspace-write",
    )
    service = Interactive(snapshot)
    screen = _Screen(snapshot)
    screen._submit(service, "/approval")
    frame = screen.frame(90, 12)
    assert "继承工作区 · workspace-write" in frame
    assert "> workspace-write" in frame and "ask" not in frame
    for key in ("up", "up", "\r"):
        screen.key(service, key, 12)
    assert service.requests == [("existing", "/settings approval inherit")]


def test_approval_picker_hides_auto_review_unless_enabled_or_current() -> None:
    hidden = Interactive(replace(IDLE, approval="ask", auto_review=False))
    screen = _Screen(hidden.current)
    screen._submit(hidden, "/approval")
    frame = screen.frame(90, 12)
    assert "auto-review" not in frame and "工作区放行" in frame
    current = Interactive(replace(IDLE, approval="auto-review", auto_review=False))
    screen = _Screen(current.current)
    screen._submit(current, "/approval")
    frame = screen.frame(90, 12)
    assert "auto-review" in frame and "> auto-review" in frame
    current.requests.clear()
    for key in ("up", "\r"):
        screen.key(current, key, 12)
    assert current.requests == [("existing", "/settings approval bypass")]


def test_session_lists_mark_pr_without_changing_load_target() -> None:
    service = Service(replace(IDLE, session_id="other"))
    rows = [
        {
            "id": "existing",
            "title": "已提交",
            "prs": [{"url": "https://github.com/org/repo/pull/42", "followups": 0}],
        },
        {"id": "other", "title": "普通会话"},
    ]
    with patch.object(service, "sessions", return_value=rows):
        screen = _Screen(service.current)
        for key in ("paste:/sessions", "\r"):
            screen.key(service, key, 16)
        assert "已提交 [PR #42]  existing" in screen.frame(90, 16)
        for key in ("paste:/resume", "\r"):
            screen.key(service, key, 16)
        frame = screen.frame(90, 16)
        assert "已提交 [PR #42]" in frame and "普通会话 [PR" not in frame
        for key in ("#", "4", "2", "\r"):
            screen.key(service, key, 16)
        assert screen.snapshot.session_id == "existing"


def test_session_label_appends_review_verdict() -> None:
    from app.tui_menu import session_label

    url = "https://github.com/org/repo/pull/42"
    assert (
        session_label(
            {
                "id": "a",
                "title": "已提交",
                "prs": [
                    {"url": "https://github.com/org/repo/pull/41", "followups": 2},
                    {"url": url, "followups": 0},
                ],
                "review_verdict": "accept",
            }
        )
        == "已提交 [PR #42] [评审 接受]"
    )
    assert (
        session_label({"id": "b", "title": "改一下", "review_verdict": "revise"})
        == "改一下 [评审 要求修改]"
    )
    assert (
        session_label({"id": "c", "title": "拒绝", "review_verdict": "reject"})
        == "拒绝 [评审 拒绝]"
    )
    assert session_label({"id": "d", "title": "普通"}) == "普通"
    assert session_label({"id": "e", "title": "未知", "review_verdict": "bogus"}) == "未知"


def test_resume_fork_and_invalidation_on_external_session_switch() -> None:
    service = Interactive()
    screen = _Screen(replace(IDLE, session_id="second"))
    screen.editor.set_text("保留")
    screen.update(IDLE)
    screen.editor.set_text("/resume")
    screen.key(service, "\r", 10)
    screen.update(replace(IDLE, session_id="second"))
    assert screen.menu is None and screen.editor.text == "保留"
    for key in ("paste:内容", "\x15", "paste:/resume", "\r", "之", "\r"):
        screen.key(service, key, 10)
    assert screen.snapshot.session_id == "existing"
    screen.update(
        replace(
            IDLE,
            messages=[
                {"role": "user", "text": "输入"},
                {"role": "assistant", "text": "早期", "entry_id": "a"},
                {"role": "assistant", "text": "最近", "entry_id": "b"},
            ],
        )
    )
    for key in ("paste:/fork", "\r", "早", "\r"):
        screen.key(service, key, 10)
    assert service.requests == [("existing", "a")]
    assert screen.snapshot.session_id == "branch"


def rewind_snapshot() -> Snapshot:
    return replace(
        IDLE,
        messages=[
            {"role": "user", "text": "第一问", "entry_id": "u1"},
            {"role": "assistant", "text": "第一答", "entry_id": "a1"},
            {"role": "user", "text": "第二问", "entry_id": "u2"},
            {"role": "assistant", "text": "第二答", "entry_id": "a2"},
        ],
    )


def test_rewind_command_opens_picker_prefills_editor_and_rewinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(rewind_snapshot())
    screen = _Screen(service.current)
    for key in ("paste:/rewind", "\r"):
        screen.key(service, key, 16)
    assert screen.menu and screen.menu.command == "/rewind"
    assert [choice.label for choice in screen.menu.choices] == ["第二问", "第一问"]
    frame = screen.frame(90, 16)
    assert "第一问" in frame and "第二问" in frame
    assert "Enter 回退到该提问之前" in frame
    screen.key(service, "\r", 16)
    assert service.actions == [("rewind", "existing", "u2")]
    assert screen.editor.text == "第二问"
    assert screen.editor.cursor == len("第二问")
    assert "已回退" in screen.notice and "已回退" in screen.frame(90, 16)
    assert [row["text"] for row in screen.snapshot.messages] == ["第一问", "第一答"]


def test_single_escape_arms_rewind_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(rewind_snapshot())
    screen = _Screen(service.current)
    with patch("app.tui.time.monotonic", return_value=10):
        assert screen.key(service, "\x1b", 16)
    assert screen.menu is None and not service.actions
    assert "再按 Esc 回退" in screen.frame(90, 16)
    screen.update(replace(service.current, running=True, turn_id="t"))
    assert "Esc 中止" in screen.frame(90, 16)


def test_double_escape_opens_rewind_picker_and_rewinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(rewind_snapshot())
    screen = _Screen(service.current)
    with patch("app.tui.time.monotonic", return_value=10):
        assert screen.key(service, "\x1b", 16)
    assert "再按 Esc 回退" in screen.frame(90, 16)
    with patch("app.tui.time.monotonic", return_value=10.5):
        assert screen.key(service, "\x1b", 16)
    assert screen.menu and screen.menu.command == "/rewind"
    assert [choice.label for choice in screen.menu.choices] == ["第二问", "第一问"]
    assert "再按 Esc 回退" not in screen.frame(90, 16)
    screen.key(service, "\r", 16)
    assert service.actions == [("rewind", "existing", "u2")]
    assert screen.editor.text == "第二问"
    assert screen.editor.cursor == len("第二问")
    assert "已回退" in screen.notice
    assert [row["text"] for row in screen.snapshot.messages] == ["第一问", "第一答"]


def test_delayed_second_escape_or_other_key_does_not_open_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(rewind_snapshot())
    screen = _Screen(service.current)
    with patch("app.tui.time.monotonic", return_value=10):
        screen.key(service, "\x1b", 16)
    with patch("app.tui.time.monotonic", return_value=12):
        screen.key(service, "\x1b", 16)
    assert screen.menu is None and not service.actions
    assert "再按 Esc 回退" in screen.frame(90, 16)
    screen.key(service, "a", 16)
    assert "再按 Esc 回退" not in screen.frame(90, 16)
    with patch("app.tui.time.monotonic", return_value=12.2):
        screen.key(service, "\x1b", 16)
    assert screen.menu is None
    assert "再按 Esc 回退" in screen.frame(90, 16)


def test_escape_handled_by_modal_or_pending_does_not_arm_rewind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(rewind_snapshot())
    panel_screen = _Screen(service.current)
    panel_screen.key(service, "\x1f", 16)
    assert panel_screen.panel
    with patch("app.tui.time.monotonic", return_value=10):
        panel_screen.key(service, "\x1b", 16)
    assert panel_screen.panel is None and panel_screen.menu is None
    assert "再按 Esc 回退" not in panel_screen.frame(90, 16)
    with patch("app.tui.time.monotonic", return_value=10.1):
        panel_screen.key(service, "\x1b", 16)
    assert panel_screen.menu is None
    assert "再按 Esc 回退" in panel_screen.frame(90, 16)

    menu_screen = _Screen(service.current)
    menu_screen.layout(90, 16)
    menu_screen.key(service, "\x12", 16)
    assert menu_screen.menu and menu_screen.menu.command == "回顾"
    with patch("app.tui.time.monotonic", return_value=20):
        menu_screen.key(service, "\x1b", 16)
    assert menu_screen.menu is None
    assert "再按 Esc 回退" not in menu_screen.frame(90, 16)
    with patch("app.tui.time.monotonic", return_value=20.1):
        menu_screen.key(service, "\x1b", 16)
    assert menu_screen.menu is None
    assert "再按 Esc 回退" in menu_screen.frame(90, 16)

    pending = Service(
        replace(
            rewind_snapshot(),
            running=True,
            pending={"kind": "approval", "request_id": "a"},
        )
    )
    pending_screen = _Screen(pending.current)
    pending_screen.editor.set_text("x")
    with patch("app.tui.time.monotonic", return_value=30):
        pending_screen.key(pending, "\x1b", 16)
    assert pending_screen.menu is None
    assert not pending.actions
    assert "再按 Esc 回退" not in pending_screen.frame(90, 16)

    suggestion = _Screen(IDLE)
    suggestion.editor.set_text("/")
    suggestion.layout(90, 16)
    with patch("app.tui.time.monotonic", return_value=40):
        suggestion.key(service, "\x1b", 16)
    assert suggestion.menu is None
    assert "再按 Esc 回退" not in suggestion.frame(90, 16)
    with patch("app.tui.time.monotonic", return_value=40.1):
        suggestion.key(service, "\x1b", 16)
    assert suggestion.menu is None
    assert "再按 Esc 回退" in suggestion.frame(90, 16)


def test_rewind_without_prompts_reports_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive(IDLE)
    screen = _Screen(service.current)
    for key in ("paste:/rewind", "\r"):
        screen.key(service, key, 16)
    assert screen.menu is None
    assert "暂无可选项" in screen.notice
    assert "暂无可选项" in screen.frame(90, 16)


def test_rewind_command_in_pending_surface_opens_picker_not_answer() -> None:
    pending: Row = {"kind": "question", "request_id": "q", "question": "?", "options": ["甲"]}
    service = Interactive(replace(rewind_snapshot(), running=True, pending=pending))
    screen = _Screen(service.current)
    for key in ("paste:/rewind", "\r"):
        screen.key(service, key, 16)
    assert screen.menu and screen.menu.command == "/rewind"
    assert not service.actions


def test_steer_and_manage_specific_queue_item() -> None:
    service = Interactive(
        replace(
            IDLE,
            running=True,
            turn_id="t",
            can_steer=True,
            queued=[{"id": "q", "text": "先做"}],
        )
    )
    output = run(
        service,
        "补充\r",
        "/queue\r\r\r",
        "这个\r",
        "/queue\r\r\x1b[B\r",
        "/queue\r\r\x1b[A\r",
        "\x04",
    )
    assert "编辑排队消息" in output and "排队 1" in output
    assert service.requests == [
        ("existing", "t", "补充"),
        ("existing", "t", "q", "edit", "先做这个"),
        ("existing", "t", "q", "promote", ""),
        ("existing", "t", "q", "remove", ""),
    ]


def test_approval_isolated_from_drafts_history_and_paste() -> None:
    service = Interactive()
    screen = _Screen(IDLE)
    screen.editor.set_text("草稿")
    screen.update(replace(IDLE, pending={"kind": "approval", "request_id": "a"}))
    for key in ("up", "paste:/allow", "\r"):
        screen.key(service, key, 10)
    assert not service.actions and not service.requests
    assert "手动输入" in screen.notice
    screen.update(IDLE)
    assert screen.editor.text == "草稿"


def test_editor_between_rules_and_completion_above_footer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    screen = _Screen(replace(IDLE, approval="ask", thinking="high", provider="local"))
    rows, cursor = screen.layout(80, 24)
    assert "τ tao" not in rows[1] and "/help" not in "".join(rows)
    assert "/project" in "".join(rows[:4]) and re.search(r"\d\d:\d\d", rows[1])
    assert IDLE.session_id not in "".join(rows)
    assert rows[-5].startswith("─ Ctrl+/ ") and rows[-4:-2] == [" ", "─" * 80]
    assert cursor == "\x1b[21;2H"
    assert "/project" in rows[-2] and "ask" in rows[-2]
    assert rows[-1].endswith("(local) demo • high")
    screen.key(Service(), "\x1f", 24)
    assert "/resume" in screen.frame(80, 24)
    screen.key(Service(), "\x1f", 24)
    screen.editor.set_text("你好\n世界")
    rows, cursor = screen.layout(80, 24)
    assert rows[-5:-3] == [" 你好", " 世界"] and cursor == "\x1b[21;6H"
    screen.editor.set_text("/")
    rows, cursor = screen.layout(80, 24)
    index = rows.index(" /")
    assert rows[index + 1] == "─" * 80
    assert rows[index + 2].startswith("> /help")
    assert cursor == f"\x1b[{index + 1};3H"
    screen.key(Service(), "\x1b", 24)
    rows, cursor = screen.layout(80, 24)
    assert rows[-4] == " /" and cursor == "\x1b[21;3H"


@pytest.mark.parametrize(("width", "height"), [(8, 4), (18, 7), (38, 12), (100, 24)])
def test_layout_keeps_cursor_and_rows_inside_terminal(width: int, height: int) -> None:
    screen = _Screen(replace(IDLE, cwd="/目录/" * 20, model="模型" * 20, approval="read-only"))
    for draft in ("", "多行\n" * 20 + "中文", "/", "长" * 66):
        screen.editor.set_text(draft)
        rows, cursor = screen.layout(width, height)
        assert len(rows) == height
        assert all(cells(re.sub(r"\x1b\[[0-9;]*m", "", row)) <= width for row in rows)
        y, x = map(int, re.findall(r"\d+", cursor))
        assert 1 <= y <= height and 1 <= x <= width


def test_incremental_redraw_toggles_and_narrow_footer() -> None:
    service = Interactive(
        replace(
            IDLE,
            provider="locally-hosted",
            model="very-long-model-name-for-test",
            stats={"context_tokens": 1500, "context_window": 6000, "total": 2800},
            messages=[
                {"role": "assistant", "text": "正文", "thinking": "思考段落"},
                {"role": "tool", "name": "ls", "text": "文件详情"},
            ],
        )
    )
    screen = _Screen(service.current)
    frame = screen.frame(34, 10)
    assert "上下文 25%" in frame and "思考段落" not in frame and "文件详情" not in frame
    for key in ("\x14", "\x0f"):
        screen.key(service, key, 10)
    frame = screen.frame(80, 10)
    assert "思考段落" in frame and "文件详情" in frame and "1,500/6,000" not in frame
    output = run(service, "增量输入", "\x04")
    assert output.count("正文") == 1
    assert output.count("\x1b[?2026h") >= 2


def test_alt_v_queue_and_take_restores_images_and_text() -> None:
    from app.tui_media import image_attachment

    photo = image_attachment(b"GIF89a")
    service = Interactive(
        replace(IDLE, running=True, turn_id="run", can_steer=True, can_submit=True)
    )
    screen = _Screen(service.current)
    with (
        patch("app.tui.clipboard_image", return_value=photo),
        patch.object(service, "steer") as enqueue,
    ):
        for key in ("alt-v", "paste:对比", "alt-v"):
            screen.key(service, key, 12)
        assert "[Image #1]对比[Image #2]" in screen.frame(80, 12)
        screen.key(service, "\r", 12)
        enqueue.assert_called_once_with(
            "existing", "run", "对比", images=[photo.payload(), photo.payload()]
        )
    assert not screen.editor.attachments and not screen.editor.text
    screen.update(
        replace(
            service.current,
            queued=[
                {"id": "q1", "text": "早一点"},
                {"id": "q2", "text": "对比", "image_count": 2},
            ],
        )
    )
    screen.key(service, "paste:草稿", 12)
    rows, cursor = screen.layout(80, 12)
    visible = "\n".join(rows)
    assert len(rows) == 12 and visible.index("早一点") < visible.index("对比") < visible.index(
        "草稿"
    )
    assert "Esc 中止" in visible and "Ctrl+↑ 取回" in visible
    assert "[Image #2]" in visible and photo.data not in visible
    assert cursor.endswith(";6H")
    with patch.object(service, "take", return_value=("已更新", [photo.payload()] * 2)) as take:
        screen.key(service, "ctrl-up", 12)
        take.assert_called_once_with("existing", "run", "q2")
    assert screen.editor.message == "已更新\n草稿"
    assert [a.payload() for a in screen.editor.attachments] == [photo.payload()] * 2
    assert [item["id"] for item in screen.snapshot.queued] == ["q1"]
    assert "[Image #1][Image #2]已更新" in screen.frame(80, 12)
    with patch.object(service, "take", side_effect=ClientError("消息已被取走")):
        screen.key(service, "ctrl-up", 12)
    assert screen.editor.message == "已更新\n草稿" and "已被取走" in screen.notice
    screen.update(replace(service.current, queued=[]))
    assert "早一点" not in screen.frame(80, 12)


def test_alt_v_key_sequences_and_paste_boundary() -> None:
    from app.tui import _keys

    chunks = iter(["\x1b", "v", "\x1b[118;3u", "\x1b[27;3;118~", "\x1b[200~\x1bv\x1b[201~"])
    keys = _keys(lambda: next(chunks))
    for expected in ["alt-v"] * 3 + ["paste: v"]:
        assert next(key for key in keys if key) == expected


def test_stale_idle_snapshot_can_enqueue_without_replaying_request() -> None:
    service = Interactive(replace(IDLE, can_submit=True, can_steer=True))
    screen = _Screen(service.current)
    with patch.object(service, "submit", return_value=None) as submit:
        screen.key(service, "paste:稍后", 12)
        screen.key(service, "\r", 12)
        submit.assert_called_once_with("existing", "稍后", images=[])
    assert "已加入队列" in screen.notice and not screen.editor.text
    assert not service.requests


def test_compact_submits_without_blocking_and_shows_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    service = Interactive()
    screen = _Screen(service.current)
    for key in ("paste:/compact", "\r"):
        screen.key(service, key, 16)
    assert service.requests == [("compact", "existing")]
    assert not screen.editor.text
    screen.update(replace(service.current, compacting=True))
    assert "正在压缩" in screen.frame(80, 16)
    screen.update(
        replace(
            service.current,
            compacting=False,
            messages=[
                {
                    "role": "compaction",
                    "entry_id": "c1",
                    "text": "历史摘要",
                    "folded": 1,
                    "tokens_after": 8,
                }
            ],
        )
    )
    assert "已压缩 1 条历史记录" in screen.frame(80, 16)
    screen.update(
        replace(
            service.current,
            compaction_result={"id": 1, "text": "摘要未减少上下文, 已保留原文"},
        )
    )
    assert "未减少" in screen.notice


def test_queue_preview_respects_height_and_esc_priority() -> None:
    service = Interactive(
        replace(
            IDLE,
            running=True,
            can_steer=True,
            queued=[{"id": str(i), "text": f"事项{i}\n\x1b[2J"} for i in range(9)],
        )
    )
    screen = _Screen(service.current)
    for height in range(3, 22):
        rows, _ = screen.layout(32, height)
        assert len(rows) == height and "\x1b[2J" not in "".join(rows)
    assert "事项8" in screen.frame(60, 12)
    with patch.object(service, "take") as take:
        for key in ("\x1f", "\x1b", "/", "\x1b", "\x15", "paste:/queue", "\r", "\x1b"):
            screen.key(service, key, 12)
        screen.key(service, "paste:@file", 12)
        assert "Esc 收起" in screen.frame(80, 12)
        screen.key(service, "\x1b", 12)
        screen.key(service, "\x15", 12)
        for key in ("paste:/queue", "\r", "\r", "\r"):
            screen.key(service, key, 12)
        assert screen.editing
        screen.key(service, "\x1b", 12)
        assert not screen.editing
        screen.update(replace(service.current, pending={"kind": "approval", "request_id": "a"}))
        screen.key(service, "\x1b", 12)
        screen.key(service, "ctrl-up", 12)
        screen.update(replace(service.current, pending={"kind": "question", "request_id": "q"}))
        screen.key(service, "\x1b", 12)
        take.assert_not_called()
    assert not service.actions and not service.requests


def test_ctrl_up_takes_queue_tail_without_interrupting() -> None:
    service = Interactive(
        replace(IDLE, running=True, turn_id="run", queued=[{"id": "q", "text": "接着做"}])
    )
    with patch.object(service, "take", return_value=("接着做", [])) as take:
        output = run(service, "\x1b[1;", "5A", "\x04")
        take.assert_called_once_with("existing", "run", "q")
    assert "已取回队尾消息" in output and not service.actions


def test_image_draft_survives_old_server_and_full_take() -> None:
    from app.tui_media import image_attachment

    service = Interactive(replace(IDLE, running=True, can_steer=True, turn_id="run"))
    screen = _Screen(service.current)
    screen.editor.attach(image_attachment(b"GIF89a"))
    screen.key(service, "paste:草稿", 12)
    screen.key(service, "\r", 12)
    assert "升级" in screen.notice and not service.requests
    screen.update(
        replace(
            service.current,
            can_submit=True,
            queued=[{"id": "full", "text": "已排队", "image_count": 4}],
        )
    )
    with patch.object(service, "take") as take:
        screen.key(service, "ctrl-up", 12)
        take.assert_not_called()
    assert "超过 4 张" in screen.notice
    assert "[Image #1]草稿" in screen.frame(80, 12)
    assert screen.snapshot.queued[0]["id"] == "full"
