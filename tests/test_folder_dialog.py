"""系统文件夹选择框: 选中、取消、以及没有图形界面时的错误.

不启动真实对话框. 平台命令和退出码由注入的 runner 复现.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Callable, Sequence
from typing import Any, cast
from unittest import mock

import pytest

from app.web.folder_dialog import (
    CommandResult,
    FolderDialogError,
    FolderPick,
    _default_runner,
    _tk_pick,
    pick_folder,
)


def _powershell(name: str) -> str | None:
    if name in {"powershell.exe", "powershell"}:
        return "powershell.exe"
    return None


def _no_tk() -> str | None:
    raise AssertionError("取消或成功后不应再打开 tkinter")


def _refuse(argv: Sequence[str]) -> CommandResult:
    raise AssertionError(argv)


def test_windows_selected_uses_foreground_dialog() -> None:
    seen: list[Sequence[str]] = []

    def runner(argv: Sequence[str]) -> CommandResult:
        seen.append(tuple(argv))
        return CommandResult(0, "C:\\work\\tao\r\n", "")

    result = pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=_no_tk)
    assert result == FolderPick(False, "C:\\work\\tao")
    argv = list(seen[0])
    assert argv[:5] == ["powershell.exe", "-NoProfile", "-STA", "-WindowStyle", "Hidden"]
    import base64

    script = base64.b64decode(argv[argv.index("-EncodedCommand") + 1]).decode("utf-16-le")
    assert "FolderBrowserDialog" in script
    assert "TopMost = $true" in script
    assert "SetForegroundWindow" in script
    assert "UserInteractive" in script
    assert "\n'@\n" in script


def test_windows_reuses_compiled_foreground_helper() -> None:
    seen: list[Sequence[str]] = []

    def runner(argv: Sequence[str]) -> CommandResult:
        seen.append(tuple(argv))
        return CommandResult(0, "C:\\work\\tao\r\n", "")

    pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=_no_tk)
    argv = list(seen[0])
    import base64

    script = base64.b64decode(argv[argv.index("-EncodedCommand") + 1]).decode("utf-16-le")
    assert "Add-Type -LiteralPath $cacheFile" in script
    assert "-OutputAssembly $tempFile" in script
    assert "$env:LOCALAPPDATA" in script
    assert "$PSVersionTable.PSEdition" in script
    assert script.index("Add-Type -LiteralPath $cacheFile") < script.index(
        "-OutputAssembly $tempFile"
    )
    assert script.count("Add-Type -TypeDefinition $foregroundSource\n") == 1
    assert "Add-Type -AssemblyName System.Drawing" not in script
    assert sum(len(part) for part in argv) < 30000


def test_windows_cancel_does_not_open_another_dialog() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(1, "", "")

    result = pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=_no_tk)
    assert result == FolderPick(True, None)


def test_windows_headless_falls_back_to_tk_then_reports_both() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(2, "", "当前会话没有交互式桌面, 无法打开文件夹选择框")

    def choose() -> str:
        return "D:\\work"

    picked = pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=choose)
    assert picked == FolderPick(False, "D:\\work")

    def fail() -> str | None:
        raise FolderDialogError("当前 Python 没有 tkinter, 无法打开文件夹选择框")

    with pytest.raises(FolderDialogError, match="绝对路径") as caught:
        pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=fail)
    message = str(caught.value)
    assert "交互式桌面" in message
    assert "tkinter" in message


def test_windows_without_powershell_explains_how_to_continue() -> None:
    def fail() -> str | None:
        raise FolderDialogError("当前 Python 没有 tkinter, 无法打开文件夹选择框")

    with pytest.raises(FolderDialogError, match="powershell") as caught:
        pick_folder(system="win32", runner=_refuse, which=lambda name: None, tk_picker=fail)
    assert "绝对路径" in str(caught.value)


def test_windows_keeps_drive_root() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(0, "C:\\\n", "")

    result = pick_folder(system="win32", runner=runner, which=_powershell, tk_picker=_no_tk)
    assert result.path == "C:\\"


def test_macos_selected_strips_trailing_slash() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        assert argv[0] == "/usr/bin/osascript"
        assert argv[1] == "-e"
        assert "choose folder" in argv[2]
        return CommandResult(0, "/Users/me/proj/\n", "")

    result = pick_folder(
        system="darwin",
        runner=runner,
        which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
    )
    assert result == FolderPick(False, "/Users/me/proj")


def test_macos_cancel() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(1, "", "execution error: User canceled. (-128)\n")

    result = pick_folder(
        system="darwin",
        runner=runner,
        which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
    )
    assert result == FolderPick(True, None)


def test_macos_without_a_gui_is_an_error() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(1, "", "execution error: no user interaction is permitted.\n")

    with pytest.raises(FolderDialogError, match="绝对路径") as caught:
        pick_folder(
            system="darwin",
            runner=runner,
            which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
        )
    assert "user interaction" in str(caught.value).lower()


def test_macos_script_error_is_not_a_cancel() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(1, "", "execution error: syntax error (-2741)\n")

    with pytest.raises(FolderDialogError, match="syntax error"):
        pick_folder(
            system="darwin",
            runner=runner,
            which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
        )


def test_macos_runner_failure_is_reported() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        raise FolderDialogError("找不到文件夹选择程序: osascript")

    with pytest.raises(FolderDialogError, match="osascript"):
        pick_folder(
            system="darwin",
            runner=runner,
            which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
        )


def test_windows_runner_failure_can_fall_back_to_tk() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        raise FolderDialogError("找不到文件夹选择程序: powershell.exe")

    result = pick_folder(
        system="win32",
        runner=runner,
        which=_powershell,
        tk_picker=lambda: "D:\\ok",
    )
    assert result.path == "D:\\ok"


def test_linux_tk_cancel_when_no_desktop_tool_is_installed() -> None:
    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1"},
        runner=_refuse,
        which=lambda name: None,
        tk_picker=lambda: None,
    )
    assert result == FolderPick(True, None)


def test_macos_missing_osascript() -> None:
    with pytest.raises(FolderDialogError, match="osascript"):
        pick_folder(system="darwin", runner=_refuse, which=lambda name: None)


def test_linux_zenity_selected() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        assert list(argv) == [
            "/usr/bin/zenity",
            "--file-selection",
            "--directory",
            "--title=选择工作区文件夹",
        ]
        return CommandResult(0, "/home/me/proj\n", "")

    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1"},
        runner=runner,
        which=lambda name: "/usr/bin/zenity" if name == "zenity" else None,
        tk_picker=_no_tk,
    )
    assert result.path == "/home/me/proj"


def test_linux_cancel_does_not_open_the_next_tool() -> None:
    calls: list[str] = []

    def runner(argv: Sequence[str]) -> CommandResult:
        calls.append(argv[0])
        return CommandResult(1, "", "")

    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1"},
        runner=runner,
        which=lambda name: "/usr/bin/" + name if name in {"zenity", "kdialog"} else None,
        tk_picker=_no_tk,
    )
    assert result.cancelled
    assert calls == ["/usr/bin/zenity"]


def test_linux_display_failure_uses_kdialog() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        if argv[0].endswith("zenity"):
            return CommandResult(1, "", "Unable to init server: Could not connect to display\n")
        assert list(argv[1:]) == [
            "--getexistingdirectory",
            "/home/me",
            "--title",
            "选择工作区文件夹",
        ]
        return CommandResult(0, "/home/me/other\n", "")

    result = pick_folder(
        system="linux",
        environ={"WAYLAND_DISPLAY": "wayland-0", "HOME": "/home/me"},
        runner=runner,
        which=lambda name: "/usr/bin/" + name if name in {"zenity", "kdialog"} else None,
        tk_picker=_no_tk,
    )
    assert result.path == "/home/me/other"


def test_linux_without_display_does_not_spawn_a_dialog() -> None:
    with pytest.raises(FolderDialogError, match="图形界面") as caught:
        pick_folder(
            system="linux",
            environ={},
            runner=_refuse,
            which=lambda name: "/usr/bin/" + name,
        )
    assert "绝对路径" in str(caught.value)


def test_linux_unavailable_tools_explain_the_failure() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(1, "", "cannot open display\n")

    def fail() -> str | None:
        raise FolderDialogError("没有可用的图形会话")

    with pytest.raises(FolderDialogError, match="绝对路径") as caught:
        pick_folder(
            system="linux",
            environ={"DISPLAY": ":1"},
            runner=runner,
            which=lambda name: "/usr/bin/zenity" if name == "zenity" else None,
            tk_picker=fail,
        )
    assert "cannot open display" in str(caught.value)
    assert "图形会话" in str(caught.value)


def test_unix_root_is_preserved() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(0, "/\n", "")

    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1"},
        runner=runner,
        which=lambda name: "/usr/bin/zenity" if name == "zenity" else None,
        tk_picker=_no_tk,
    )
    assert result.path == "/"


def test_blank_selection_is_cancel() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        del argv
        return CommandResult(0, " \n", "")

    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1"},
        runner=runner,
        which=lambda name: "/usr/bin/zenity" if name == "zenity" else None,
        tk_picker=_no_tk,
    )
    assert result == FolderPick(True, None)


def test_default_runner_reads_command_output() -> None:
    result = _default_runner(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write('/tmp/项目'.encode())"]
    )
    assert result == CommandResult(0, "/tmp/项目", "")


def test_default_runner_reports_a_missing_program() -> None:
    with pytest.raises(FolderDialogError, match="找不到"):
        _default_runner(["tao-nonexistent-picker-for-test"])


def test_default_runner_reports_oserror() -> None:
    with (
        mock.patch("app.web.folder_dialog.spawn", side_effect=OSError("boom")),
        pytest.raises(FolderDialogError, match="无法启动"),
    ):
        _default_runner(["/usr/bin/zenity"])


def _install_tk(ask: Callable[..., str]) -> tuple[Any, Any]:
    tk = cast(Any, types.ModuleType("tkinter"))
    dialog = cast(Any, types.ModuleType("tkinter.filedialog"))
    destroyed: list[bool] = []

    class Tk:
        def withdraw(self) -> None:
            return None

        def attributes(self, *args: object) -> None:
            del args

        def update(self) -> None:
            return None

        def destroy(self) -> None:
            destroyed.append(True)

    tk.Tk = Tk
    tk.TclError = type("TclError", (Exception,), {})
    dialog.askdirectory = ask
    tk.destroyed = destroyed
    return tk, dialog


def test_tk_pick_returns_directory_and_destroys_the_root() -> None:
    seen: dict[str, object] = {}

    def askdirectory(**kwargs: object) -> str:
        seen["kwargs"] = kwargs
        return "/data/proj"

    tk, dialog = _install_tk(askdirectory)
    with mock.patch.dict(sys.modules, {"tkinter": tk, "tkinter.filedialog": dialog}):
        assert _tk_pick() == "/data/proj"
    assert tk.destroyed == [True]
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["mustexist"] is True
    assert kwargs["title"] == "选择工作区文件夹"


def test_tk_pick_blank_is_cancel() -> None:
    def askdirectory(**kwargs: object) -> str:
        del kwargs
        return ""

    tk, dialog = _install_tk(askdirectory)
    with mock.patch.dict(sys.modules, {"tkinter": tk, "tkinter.filedialog": dialog}):
        assert _tk_pick() is None


def test_tk_pick_without_display() -> None:
    def askdirectory(**kwargs: object) -> str:
        del kwargs
        return "/tmp"

    tk, dialog = _install_tk(askdirectory)

    class Broken:
        def __init__(self) -> None:
            raise tk.TclError("no display")

    tk.Tk = Broken
    with (
        mock.patch.dict(sys.modules, {"tkinter": tk, "tkinter.filedialog": dialog}),
        pytest.raises(FolderDialogError, match="图形会话"),
    ):
        _tk_pick()


def test_tk_pick_ignores_topmost_failure() -> None:
    def askdirectory(**kwargs: object) -> str:
        del kwargs
        return "/data/proj"

    tk, dialog = _install_tk(askdirectory)

    class Tk:
        def withdraw(self) -> None:
            return None

        def attributes(self, *args: object) -> None:
            del args
            raise tk.TclError("no topmost")

        def update(self) -> None:
            return None

        def destroy(self) -> None:
            return None

    tk.Tk = Tk
    with mock.patch.dict(sys.modules, {"tkinter": tk, "tkinter.filedialog": dialog}):
        assert _tk_pick() == "/data/proj"


def test_tk_pick_without_tkinter() -> None:
    real_import = __import__

    def guarded(name: str, *args: object, **kwargs: object) -> object:
        if name == "tkinter" or name.startswith("tkinter."):
            raise ImportError("no tk")
        return cast(Any, real_import)(name, *args, **kwargs)

    with (
        mock.patch("builtins.__import__", guarded),
        pytest.raises(FolderDialogError, match="tkinter"),
    ):
        _tk_pick()


def test_runner_failure_on_linux_tries_the_next_dialog() -> None:
    def runner(argv: Sequence[str]) -> CommandResult:
        if argv[0].endswith("zenity"):
            raise FolderDialogError("找不到文件夹选择程序: zenity")
        return CommandResult(0, "/srv/work\n", "")

    result = pick_folder(
        system="linux",
        environ={"DISPLAY": ":1", "HOME": "/srv"},
        runner=runner,
        which=lambda name: "/usr/bin/" + name if name in {"zenity", "kdialog"} else None,
        tk_picker=_no_tk,
    )
    assert result.path == "/srv/work"
