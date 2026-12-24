import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.files import opener


def test_precedence() -> None:
    assert opener.validate_settings({}) == {"default": "preview", "fallback": "ask", "rules": {}}
    settings = opener.validate_settings({"rules": {".PY": "preview", "code": "system"}})
    assert settings["rules"] == {".py": "preview", "code": "system"}
    assert opener.preferred("main.Py", settings) == "preview"
    assert opener.preferred("main.ts", settings) == "system"
    assert opener.preferred("other.unknown", settings) == "preview"
    archives = opener.validate_settings({"rules": {".tar.gz": "preview", ".gz": "system"}})
    assert opener.preferred("backup.TAR.GZ", archives) == "preview"
    assert opener.preferred("backup.gz", archives) == "system"


@pytest.mark.parametrize(
    ("extension", "kind"),
    [
        ("png", "image"),
        ("pdf", "document"),
        ("wav", "audio"),
        ("mp4", "video"),
        ("zip", "archive"),
        ("txt", "text"),
    ],
)
def test_categories(extension: str, kind: str) -> None:
    assert opener.preferred(f"a.{extension}", {"rules": {kind: "system"}}) == "system"


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"extra": True},
        {"default": "ask"},
        {"fallback": "preview"},
        {"rules": []},
        {"rules": {"bad": "system"}},
        {"rules": {".x": 1}},
        {"rules": {".A": "preview", ".a": "system"}},
        {"default": "code.exe"},
    ],
)
def test_invalid(value: object) -> None:
    with pytest.raises(ValueError):
        opener.validate_settings(value)


@pytest.mark.parametrize("name", ["cmd.exe", "python.exe", "node", "bash", "code.cmd", "pwsh"])
def test_unsafe_application(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        opener.validate_settings({"fallback": str(tmp_path / name)})


@pytest.fixture
def editor(tmp_path: Path) -> Path:
    app = tmp_path / ("Code.exe" if os.name == "nt" else "code")
    app.touch(mode=0o755)
    header = b"MZ" if os.name == "nt" else b"\x7fELF"
    app.write_bytes(b"\xcf\xfa\xed\xfe" if sys.platform == "darwin" else header)
    return app


def test_editor_line_and_safe_fallback(editor: Path) -> None:
    target = editor.with_name("a & b.py")
    target.touch()
    settings = opener.validate_settings({"rules": {"code": str(editor)}, "fallback": "system"})
    system = Mock()
    with patch.object(opener, "spawn") as spawn:
        spawn.return_value.wait.side_effect = subprocess.TimeoutExpired([], 1)
        opener.launch(target, settings, "preferred", 7, system)
        assert spawn.call_args.args[0] == [str(editor), "--goto", f"{target}:7"]
        spawn.side_effect = OSError
        with pytest.raises(ValueError):
            opener.launch(target, settings, "external", 0, system)
    system.assert_not_called()


def test_fallback_order_and_dedup(editor: Path) -> None:
    target = editor.with_name("notes.txt")
    target.touch()
    second = editor.with_name("notepad.exe" if os.name == "nt" else "gedit")
    second.touch(mode=0o755)
    second.write_bytes(editor.read_bytes())
    system = Mock()
    with patch.object(opener, "spawn") as spawn:
        spawn.return_value.wait.return_value = 1
        settings = opener.validate_settings({"default": str(editor), "fallback": str(second)})
        opener.launch(target, settings, "preferred", 0, system)
        assert [call.args[0][0] for call in spawn.call_args_list] == [str(editor), str(second)]
        system.assert_called_once_with(target)
        spawn.reset_mock()
        settings["fallback"] = str(editor)
        system.side_effect = OSError
        with pytest.raises(OSError):
            opener.launch(target, settings, "external", 0, system)
        spawn.assert_called_once()


def test_modes(editor: Path) -> None:
    target = editor.with_name("notes.txt")
    target.touch()
    system = Mock()
    with patch.object(opener, "spawn") as spawn:
        spawn.return_value.wait.return_value = 0
        opener.launch(target, {"fallback": str(editor)}, "external", 0, system)
        opener.launch(target, {"fallback": str(editor)}, "fallback", 0, system)
        assert spawn.call_count == 2
        opener.launch(target, {"default": str(editor)}, "system", 0, system)
        system.assert_called_once_with(target)
        for mode in ("fallback", "invalid"):
            with pytest.raises(ValueError):
                opener.launch(target, {}, mode, 0, system)


@pytest.mark.parametrize(
    "name", ["a.EXE", "a.cmd", "a.py", "a.js", "a.lnk", "a.desktop", "a.ps1", "a.sh"]
)
def test_system_blocked(tmp_path: Path, name: str) -> None:
    target = tmp_path / name
    target.touch()
    system = Mock()
    with pytest.raises(ValueError):
        opener.launch(target, {}, "system", 0, system)
    system.assert_not_called()


def test_missing_editor_is_valid_and_falls_back(editor: Path) -> None:
    editor.unlink()
    settings = opener.validate_settings({"default": str(editor), "fallback": "system"})
    target = editor.with_name("file.txt")
    target.touch()
    system = Mock()
    opener.launch(target, settings, "preferred", 0, system)
    system.assert_called_once_with(target)
    target.write_bytes(b"#!/bin/sh\n")
    with pytest.raises(ValueError):
        opener.launch(target, settings, "system", 0, system)
    system.assert_called_once()


def test_system_failure_tries_editor_once(editor: Path) -> None:
    settings = opener.validate_settings({"default": "system", "fallback": str(editor)})
    target = editor.with_name("file.txt")
    target.touch()
    system = Mock(side_effect=OSError)
    with patch.object(opener, "spawn") as spawn:
        spawn.return_value.wait.return_value = 0
        opener.launch(target, settings, "preferred", 0, system)
        spawn.assert_called_once()
    system.assert_called_once_with(target)


def test_custom_viewer_for_unrecognized_type(editor: Path) -> None:
    viewer = editor.rename(editor.with_name("CAD Viewer" + editor.suffix))
    target = editor.with_name("unit 12.dwg")
    target.write_bytes(b"\0\xff")
    system = Mock()
    with patch.object(opener, "spawn") as spawn:
        spawn.return_value.wait.return_value = 0
        opener.launch(target, {"default": str(viewer)}, "preferred", 1, system)
        assert spawn.call_args.args[0] == [str(viewer), str(target)]
    system.assert_not_called()


def test_picker(editor: Path) -> None:
    with patch.object(
        opener, "_choose", side_effect=[None, str(editor), str(editor.parent / "sh")]
    ):
        assert opener.pick_application() is None
        assert opener.pick_application() == str(editor)
        with pytest.raises(ValueError):
            opener.pick_application()
