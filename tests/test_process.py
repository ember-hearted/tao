"""真实启动脚本, Windows 上检测子进程是否有可见的控制台窗口."""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai.process import (
    console_window,
    ensure_inheritable_console,
    pipe_creationflags,
    shell_creationflags,
    spawn,
)

_CHECK_CONSOLE = """
import os
import sys
if sys.platform == 'win32':
    import ctypes
    console = ctypes.windll.kernel32.GetConsoleWindow
    console.restype = ctypes.c_void_p
    visible = ctypes.windll.user32.IsWindowVisible
    visible.argtypes = [ctypes.c_void_p]
    hwnd = int(console() or 0)
    parent = int(os.environ.get("TAO_TEST_CONSOLE", "0"))
    if hwnd and visible(hwnd) and hwnd != parent:
        raise RuntimeError("visible console")
print('ok')
"""

_CREATE_NEW_CONSOLE = 0x00000010
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
HAS_BASH = shutil.which("bash") is not None


def _console_env() -> dict[str, str]:
    env = dict(os.environ)
    env["TAO_TEST_CONSOLE"] = str(console_window())
    return env


def test_repeated_python_tools_have_no_visible_console(tmp_path: Path) -> None:
    args = [sys.executable, "-c", _CHECK_CONSOLE]
    log = tmp_path / "python.log"

    async def run_command() -> None:
        async with spawn(args, cwd=str(tmp_path), env=_console_env(), log=log, grace=2) as poll:
            async with asyncio.timeout(10):
                while poll() is None:
                    await asyncio.sleep(0.01)
            assert poll() == 0, log.read_bytes()
        assert log.read_bytes().strip() == b"ok"

    for _ in range(5):
        with spawn(args, env=_console_env()) as process:
            stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stderr
        assert stdout.strip() == b"ok"
        asyncio.run(run_command())


@pytest.mark.skipif(not HAS_BASH, reason="bash is required")
def test_bash_nested_python_has_no_visible_console(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    script = tmp_path / "check_console.py"
    script.write_text(_CHECK_CONSOLE, encoding="utf-8")
    command = f'"{sys.executable}" "{script}"'
    log = tmp_path / "bash.log"

    async def run_command() -> None:
        async with spawn(
            [bash, "--noprofile", "--norc", "-c", command],
            cwd=str(tmp_path),
            env=_console_env(),
            log=log,
            grace=2,
        ) as poll:
            async with asyncio.timeout(10):
                while poll() is None:
                    await asyncio.sleep(0.01)
            assert poll() == 0, log.read_bytes()
        assert b"ok" in log.read_bytes()

    asyncio.run(run_command())


@pytest.mark.skipif(os.name != "nt" or not HAS_BASH, reason="requires Windows and Bash")
def test_bash_keeps_windowless_host_windowless(tmp_path: Path) -> None:
    host = """
import asyncio
import os
from types import SimpleNamespace

from ai.process import console_window
from ai.tool import ToolContext
from workspace.tools.bash import BashTool

assert console_window() == 0
context = ToolContext(cwd=os.getcwd(), signal=SimpleNamespace(aborted=False))
result = asyncio.run(BashTool().execute("test", {"command": "echo ok"}, context))
assert not result.is_error, result.content
assert console_window() == 0, "Bash opened a console for the host"
"""
    result = subprocess.run(
        [sys.executable, "-c", host],
        cwd=tmp_path,
        creationflags=_CREATE_NO_WINDOW,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_posix_spawn_flags_stay_clear() -> None:
    if os.name == "nt":
        pytest.skip("POSIX flags")
    assert pipe_creationflags() == 0
    assert shell_creationflags(console_window=True) == (0, False)
    assert shell_creationflags(console_window=False) == (0, False)
    assert console_window() == 0
    assert ensure_inheritable_console() is False


def test_windows_pipe_children_use_create_no_window() -> None:
    with patch("ai.process.os.name", "nt"):
        flags = pipe_creationflags()
    assert flags == getattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW)
    assert flags & _DETACHED_PROCESS == 0


def test_windows_shell_inherits_or_hides_new_console() -> None:
    with patch("ai.process.os.name", "nt"):
        inherited, hide_inherited = shell_creationflags(console_window=True)
        created, hide_created = shell_creationflags(console_window=False)
    assert inherited == _CREATE_NEW_PROCESS_GROUP
    assert hide_inherited is False
    assert created == _CREATE_NEW_PROCESS_GROUP | _CREATE_NEW_CONSOLE
    assert hide_created is True
    for flags in (inherited, created):
        assert flags & _CREATE_NO_WINDOW == 0
        assert flags & _DETACHED_PROCESS == 0


def test_windows_console_helpers_hide_allocated_window() -> None:
    kernel32 = MagicMock()
    user32 = MagicMock()
    kernel32.GetConsoleWindow.side_effect = [0, 99, 99]
    kernel32.GetStdHandle.side_effect = [11, 12, 13]
    kernel32.AllocConsole.return_value = 1
    ctypes = MagicMock()

    def load_dll(name: str, use_last_error: bool = False) -> MagicMock:
        del use_last_error
        return kernel32 if name == "kernel32" else user32

    ctypes.WinDLL.side_effect = load_dll
    ctypes.c_void_p = object()

    with (
        patch("ai.process.os.name", "nt"),
        patch("ai.process.import_module", return_value=ctypes),
    ):
        assert ensure_inheritable_console() is True
    user32.ShowWindow.assert_called_once_with(99, 0)
    assert kernel32.SetStdHandle.call_count == 3


def test_windows_console_helpers_keep_existing_window() -> None:
    kernel32 = MagicMock()
    kernel32.GetConsoleWindow.return_value = 42
    ctypes = MagicMock()
    ctypes.WinDLL.return_value = kernel32
    ctypes.c_void_p = object()

    with (
        patch("ai.process.os.name", "nt"),
        patch("ai.process.import_module", return_value=ctypes),
    ):
        assert console_window() == 42
        assert ensure_inheritable_console() is True
    kernel32.AllocConsole.assert_not_called()


def test_windows_console_helpers_reallocate_windowless_console() -> None:
    kernel32 = MagicMock()
    user32 = MagicMock()
    kernel32.GetConsoleWindow.side_effect = [0, 77, 77]
    kernel32.GetStdHandle.side_effect = [11, 12, 13]
    kernel32.AllocConsole.side_effect = [0, 1]
    ctypes = MagicMock()

    def load_dll(name: str, use_last_error: bool = False) -> MagicMock:
        del use_last_error
        return kernel32 if name == "kernel32" else user32

    ctypes.WinDLL.side_effect = load_dll
    ctypes.c_void_p = object()

    with (
        patch("ai.process.os.name", "nt"),
        patch("ai.process.import_module", return_value=ctypes),
    ):
        assert ensure_inheritable_console() is True
    kernel32.FreeConsole.assert_called_once()
    user32.ShowWindow.assert_called_once_with(77, 0)


def test_windows_pipe_spawn_passes_hide_flags() -> None:
    captured: dict[str, object] = {}

    def fake_popen(*args: object, **kwargs: object) -> MagicMock:
        del args
        captured.update(kwargs)
        process = MagicMock()
        process.returncode = 0
        return process

    with (
        patch("ai.process.os.name", "nt"),
        patch("ai.process.subprocess.Popen", side_effect=fake_popen),
    ):
        spawn([sys.executable, "-c", "pass"])
    flags = captured["creationflags"]
    assert isinstance(flags, int)
    assert flags & _CREATE_NO_WINDOW
    assert flags & _DETACHED_PROCESS == 0
