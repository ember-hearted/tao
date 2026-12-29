from __future__ import annotations

import pytest

from app.client import Row
from app.tui_editor import Editor
from app.tui_media import Attachment

COMMANDS: list[Row] = [
    {"name": "/help", "kind": "builtin", "description": "帮助"},
    {"name": "ping", "kind": "extension", "description": "回声"},
    {"name": "/deploy-model", "kind": "skill"},
    {"name": "/demo-two", "kind": "skill"},
    {"name": "/demo", "kind": "skill", "description": "演示"},
    {"name": "/skill:help", "kind": "skill"},
]


def test_tab_inserts_skill_at_caret_and_preserves_following_text() -> None:
    editor = Editor()
    editor.set_text("第一行\n请用/demo继续")
    for key in ("left", "left"):
        editor.key(key, COMMANDS)
    assert editor.suggestions(COMMANDS, 3) == [
        (True, "/demo", "演示"),
        (False, "/demo-two", ""),
        (False, "/deploy-model", ""),
    ]
    assert editor.key("\t", COMMANDS)
    assert editor.text == "第一行\n请用/demo 继续"
    assert editor.text[editor.cursor :] == "继续"
    assert not editor.suggestions(COMMANDS, 5)


def test_explicit_alias_extension_and_inline_skill_matches() -> None:
    editor = Editor()
    for fragment, expected in [
        ("/cmd pi", "/cmd ping "),
        ("/h", "/help "),
        ("请用/skill:h", "请用/skill:help "),
        ("请用/skill:demo", "请用/skill:demo "),
        ("注\uff1a/skill:de", "注\uff1a/skill:deploy-model "),
    ]:
        editor.set_text(fragment)
        assert editor.key("\t", COMMANDS)
        assert editor.text == expected
    editor.set_text("请用/")
    assert [name for _, name, _ in editor.suggestions(COMMANDS, 8)] == [
        "/deploy-model",
        "/demo-two",
        "/demo",
        "/skill:help",
    ]


@pytest.mark.parametrize(
    "text", ["https://example.org/demo", "/usr/bin", "5/8", "./demo", "a/demo"]
)
def test_paths_and_fractions_never_trigger_completions(text: str) -> None:
    editor = Editor()
    editor.set_text(text)
    assert not editor.suggestions(COMMANDS, 5)
    assert not editor.key("\t", COMMANDS)
    assert editor.text == text


def test_menu_wraps_scrolls_and_dismisses_without_submitting() -> None:
    editor = Editor()
    editor.set_text("/")
    editor.key("up", COMMANDS)
    assert editor.suggestions(COMMANDS, 2)[-1] == (True, "/skill:help", "")
    editor.key("down", COMMANDS)
    assert editor.suggestions(COMMANDS, 2)[0] == (True, "/help", "帮助")
    assert editor.key("\x1b", COMMANDS)
    assert not editor.suggestions(COMMANDS, 2)
    assert not editor.key("\r", COMMANDS)
    assert not editor.key("\x1b", COMMANDS)
    assert editor.text == "/"


def test_history_restores_exact_draft_and_ignores_adjacent_duplicates() -> None:
    editor = Editor()
    for message in ("一", "二", "二"):
        editor.remember(message)
    editor.set_text("草稿")
    editor.key("left", [])
    for key, expected in [("up", "二"), ("up", "一"), ("down", "二"), ("down", "草稿")]:
        assert editor.key(key, [])
        assert editor.text == expected
    assert editor.cursor == 1
    assert not editor.key("down", [])
    editor.clear()
    assert editor.key("up", []) and editor.text == "二"


def test_multiline_navigation_uses_cell_columns_and_logical_line_edges() -> None:
    editor = Editor()
    for key in ("paste:你好", "\n", "paste:abc", "left", "up", "delete", "呀"):
        assert editor.key(key, [])
    assert editor.text == "你呀\nabc"
    assert editor.key("down", [])
    assert editor.cursor == len(editor.text)
    for key in ("home", "\x7f", "\x05", "!", "\x01", "delete"):
        editor.key(key, [])
    assert editor.text == "呀abc!"
    assert editor.key("\x15", [])
    assert (editor.text, editor.cursor) == ("呀abc!", 0)


@pytest.mark.parametrize(
    ("key", "expected", "cursor"),
    [("\x15", "上\n世界\n下", 2), ("\x0b", "上\n你好\n下", 4)],
)
def test_line_deletion_stops_at_newlines(key: str, expected: str, cursor: int) -> None:
    editor = Editor("上\n你好世界\n下", 4)
    for _ in range(2):
        assert editor.key(key, [])
        assert (editor.text, editor.cursor) == (expected, cursor)


def test_ctrl_w_deletes_previous_word_and_spaces_without_crossing_lines() -> None:
    editor = Editor("上\n中文 test  后", 11)
    for text, cursor in [("上\n中文 后", 5), ("上\n后", 2), ("上\n后", 2)]:
        assert editor.key("\x17", [])
        assert (editor.text, editor.cursor) == (text, cursor)


def test_control_navigation_uses_characters_and_logical_lines() -> None:
    editor = Editor("上\n你好\n下", 3)
    for key, cursor in [("\x01", 2), ("\x06", 3), ("\x05", 4), ("\x02", 3)]:
        assert editor.key(key, [])
        assert editor.cursor == cursor
    assert editor.text == "上\n你好\n下"


def test_viewport_wraps_wide_characters_and_keeps_cursor_visible() -> None:
    editor = Editor()
    editor.key("paste:abc你\ne\u0301好!", [])
    assert editor.viewport(4, 2) == (["e\u0301好!", ""], 1, 0)
    editor.key("home", [])
    assert editor.viewport(4, 3) == (["abc", "你", "e\u0301好!"], 2, 0)
    editor.key("left", [])
    assert editor.viewport(4, 3) == (["abc", "你", "e\u0301好!"], 1, 2)
    editor.key("left", [])
    assert editor.viewport(4, 3)[1:] == (1, 0)


def test_control_characters_in_paste_are_never_executed() -> None:
    editor = Editor()
    editor.key("paste:\x1b[2J\x03\n/allow", [])
    lines, row, _ = editor.viewport(12, 3)
    assert row == 1 and lines[-1] == "/allow"
    assert "\x1b" not in editor.text and "\x03" not in editor.text


def test_images_are_single_editable_units_in_message_order() -> None:
    first = Attachment("first", "a", "image/png")
    second = Attachment("second", "b", "image/png")
    editor = Editor("前后", 1)
    editor.attach(second)
    editor.key("left", [])
    editor.attach(first)
    assert editor.viewport(30, 2) == (["前[Image #1][Image #2]后"], 0, 12)
    assert editor.attachments == [first, second]
    assert editor.message == "前后"
    editor.key("delete", [])
    assert editor.attachments == [first]
    editor.key("\x7f", [])
    assert editor.viewport(30, 2) == (["前后"], 0, 2)
    assert not editor.attachments


def test_images_do_not_become_plain_text_or_register_literal_tags() -> None:
    editor = Editor()
    editor.remember("历史")
    editor.key("paste:[Image #1]\x00", [])
    assert not editor.attachments
    item = Attachment("pic", "a", "image/jpeg")
    editor.attach(item)
    assert editor.message == "[Image #1] "
    editor.key("up", [])
    assert editor.message == "历史" and not editor.attachments
    editor.key("down", [])
    assert editor.message == "[Image #1] " and editor.attachments == [item]
    editor.pop_attachment()
    assert editor.viewport(32, 2) == (["[Image #1] "], 0, 11)


def test_ctrl_deletions_drop_matching_images_and_keep_files() -> None:
    editor = Editor()
    file = Attachment("notes", "txt")
    image = Attachment("pic", "img", "image/png")
    editor.attach(file)
    editor.attach(image)
    editor.key("\n", [])
    editor.attach(image)
    editor.key("\x17", [])
    assert editor.attachments == [file, image]
    editor.key("up", [])
    editor.key("\x0b", [])
    assert editor.attachments == [file]
    editor.attach(image)
    editor.key("\x15", [])
    assert editor.attachments == [file]
    editor.clear()
    assert editor.message == "" and not editor.attachments


def test_image_width_in_vertical_navigation_and_file_selection() -> None:
    editor = Editor()
    editor.key("paste:@file", [])
    editor.attach(Attachment("image", "img", "image/png"))
    editor.remove_file_target()
    assert editor.viewport(10, 2) == (["[Image #1]", ""], 1, 0)
    editor.key("paste:\n0123456789XY", [])
    editor.key("up", [])
    assert editor.viewport(20, 2)[1:] == (0, 10)
    editor.key("down", [])
    assert editor.viewport(20, 2)[1:] == (1, 10)
    editor.key("home", [])
    editor.key("left", [])
    editor.key("paste:/de", [])
    assert editor.key("\t", COMMANDS)
    assert editor.message.startswith("/deploy-model ")


def test_images_survive_set_text_and_ctrl_w_stops_at_image_boundary() -> None:
    image = Attachment("image", "img", "image/png")
    editor = Editor("原文", 2, [image])
    assert editor.viewport(40, 2) == (["[Image #1]原文"], 0, 14)
    editor.set_text("修改后的内容")
    assert editor.viewport(40, 2)[0] == ["[Image #1]修改后的内容"]
    editor.key("\x17", [])
    assert editor.message == "" and editor.attachments == [image]
    editor.key("\x17", [])
    assert not editor.attachments and editor.text == ""
