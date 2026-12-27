"""真实启动脚本, Windows 上检测子进程是否有可见的控制台窗口."""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ai.process import (
    console_window,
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
_STARTF_USESHOWWINDOW = 0x00000001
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
    script = tmp_path / "check_console.py"
    script.write_text(_CHECK_CONSOLE, encoding="utf-8")
    command = f'"{sys.executable}" "{script}"'
    host = f"""
import asyncio
import os
from types import SimpleNamespace

from ai.process import console_window
from ai.tool import ToolContext
from workspace.tools.bash import BashTool

assert console_window() == 0
context = ToolContext(cwd=os.getcwd(), signal=SimpleNamespace(aborted=False))
result = asyncio.run(BashTool().execute("test", {{"command": {command!r}}}, context))
assert not result.is_error, result.content
assert "ok" in result.content[0].text, result.content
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_spawn_preserves_timeout_when_group_probe_is_denied(tmp_path: Path) -> None:
    async def run_command() -> None:
        async with spawn(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=str(tmp_path),
            env={},
            log=tmp_path / "command.log",
            grace=1,
        ):
            raise TimeoutError("command timed out")

    killpg = os.killpg
    probes: list[int] = []

    def transient_denial(pid: int, sig: int) -> None:
        if sig:
            killpg(pid, sig)
            return
        probes.append(pid)
        if len(probes) == 1:
            raise PermissionError
        raise ProcessLookupError

    with (
        patch("os.killpg", transient_denial),
        pytest.raises(TimeoutError, match="command timed out"),
    ):
        asyncio.run(run_command())
    assert len(probes) == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("denied", ["SIGTERM", "SIGKILL"])
def test_spawn_propagates_signal_denial(tmp_path: Path, denied: str) -> None:
    def deny_signal(pid: int, sig: int) -> None:
        if sig == getattr(signal, denied):
            raise PermissionError(denied)

    async def run_command() -> None:
        async with spawn(
            [sys.executable, "-c", "pass"],
            cwd=str(tmp_path),
            env={},
            log=tmp_path / "command.log",
            grace=0.05,
        ) as poll:
            while poll() is None:
                await asyncio.sleep(0.01)

    with patch("os.killpg", deny_signal), pytest.raises(PermissionError, match=denied):
        asyncio.run(run_command())


@pytest.mark.skipif(os.name == "nt" or not HAS_BASH, reason="requires POSIX Bash")
def test_spawn_kills_remaining_group_when_probes_are_denied(tmp_path: Path) -> None:
    log = tmp_path / "command.log"
    killpg = os.killpg
    sent: list[int] = []

    def deny_probe(pid: int, sig: int) -> None:
        if sig == 0:
            raise PermissionError
        killpg(pid, sig)
        sent.append(sig)

    async def run_command() -> None:
        async with spawn(
            ["bash", "-c", "(trap '' TERM; echo ready; exec sleep 2) &"],
            cwd=str(tmp_path),
            env={},
            log=log,
            grace=0.1,
        ) as poll:
            async with asyncio.timeout(5):
                while poll() is None or b"ready" not in log.read_bytes():
                    await asyncio.sleep(0.01)
            assert poll() == 0

    with patch("os.killpg", deny_probe):
        asyncio.run(run_command())
    assert sent == [signal.SIGTERM, signal.SIGKILL]


def test_posix_spawn_flags_stay_clear() -> None:
    if os.name == "nt":
        pytest.skip("POSIX flags")
    assert pipe_creationflags() == 0
    assert shell_creationflags() == 0
    assert console_window() == 0


def test_windows_pipe_children_use_create_no_window() -> None:
    with patch("ai.process.os.name", "nt"):
        flags = pipe_creationflags()
    assert flags == getattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW)
    assert flags & _DETACHED_PROCESS == 0


def test_windows_shell_preserves_console_without_creating_one() -> None:
    with patch("ai.process.os.name", "nt"):
        flags = shell_creationflags()
    assert flags == _CREATE_NEW_PROCESS_GROUP
    assert flags & _CREATE_NO_WINDOW == 0
    assert flags & _CREATE_NEW_CONSOLE == 0
    assert flags & _DETACHED_PROCESS == 0


def test_windows_shell_always_starts_hidden(tmp_path: Path) -> None:
    captured: dict[str, object] = {}
    startup = SimpleNamespace(
        dwFlags=0,
        hStdInput=None,
        hStdOutput=None,
        hStdError=None,
        wShowWindow=None,
    )
    process = MagicMock()
    thread = MagicMock()
    constants = SimpleNamespace(
        STARTF_USESTDHANDLES=0x00000100,
        STARTF_USESHOWWINDOW=_STARTF_USESHOWWINDOW,
        SW_HIDE=0,
        CREATE_SUSPENDED=0x00000004,
    )
    processes = MagicMock()
    processes.STARTUPINFO.return_value = startup
    processes.GetExitCodeProcess.return_value = 0

    def create_process(*args: object) -> tuple[MagicMock, MagicMock, int, int]:
        captured["flags"] = args[5]
        captured["startup"] = args[8]
        return process, thread, 0, 0

    processes.CreateProcess.side_effect = create_process
    jobs = SimpleNamespace(
        CreateJobObject=MagicMock(return_value=MagicMock()),
        QueryInformationJobObject=MagicMock(
            side_effect=[
                {"BasicLimitInformation": {"LimitFlags": 0}},
                {"ActiveProcesses": 0},
            ]
        ),
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        JobObjectExtendedLimitInformation=9,
        JobObjectBasicAccountingInformation=1,
        SetInformationJobObject=MagicMock(),
        AssignProcessToJobObject=MagicMock(),
        TerminateJobObject=MagicMock(),
    )
    crt = MagicMock()
    crt.get_osfhandle.side_effect = [11, 12]
    events = SimpleNamespace(WaitForSingleObject=MagicMock(return_value=0), WAIT_TIMEOUT=0x102)
    modules = {
        "win32job": jobs,
        "win32process": processes,
        "win32api": MagicMock(),
        "win32con": constants,
        "msvcrt": crt,
        "win32event": events,
    }

    async def run_command() -> None:
        async with spawn(
            ["bash", "-c", "true"],
            cwd=str(tmp_path),
            env={},
            log=tmp_path / "shell.log",
            grace=0.1,
        ) as poll:
            assert poll() == 0

    with (
        patch("ai.process.os.name", "nt"),
        patch("ai.process.import_module", side_effect=modules.__getitem__),
    ):
        asyncio.run(run_command())

    flags = captured["flags"]
    assert isinstance(flags, int)
    assert flags & _CREATE_NEW_PROCESS_GROUP
    assert flags & _CREATE_NEW_CONSOLE == 0
    assert flags & _CREATE_NO_WINDOW == 0
    assert flags & _DETACHED_PROCESS == 0
    assert int(startup.dwFlags) & _STARTF_USESHOWWINDOW
    assert startup.wShowWindow == 0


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
