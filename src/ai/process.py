"""运行时进程入口. 管道用于交互, 写日志的命令退出上下文时回收整个进程组."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from importlib import import_module
from pathlib import Path
from typing import overload

from .providers.config import ProviderError, load_providers

type Poll = Callable[[], int | None]

# Win32 进程创建标志. 数值写死, 这样 Linux 上的测试也能核对 Windows 分支.
_CREATE_NEW_CONSOLE = 0x00000010
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESHOWWINDOW = 0x00000001
_SW_HIDE = 0
_STD_HANDLES = (-10, -11, -12)

_console_lock = threading.Lock()


def tool_environment() -> dict[str, str]:
    """工具进程不继承宿主密钥。MCP 可由部署者单独提供所需的环境变量。"""
    try:
        key_names = {c.key_env.upper() for c in load_providers().values() if c.key_env}
    except ProviderError:
        # 配置损坏时无法识别自定义的密钥变量, 只透传启动程序需要的环境。
        safe = {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC", "PATHEXT"}
        return {name: value for name, value in os.environ.items() if name.upper() in safe}
    return {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in key_names
        and not re.search(
            r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|^TAO_MODELS_FILE$|^BASH_(?:ENV|FUNC_)|^ENV$",
            name,
            re.I,
        )
    }


def pipe_creationflags() -> int:
    """管道子进程的创建标志. Windows 隐藏直接子进程的控制台窗口."""
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW))


def shell_creationflags(*, console_window: bool) -> tuple[int, bool]:
    """Bash 的创建标志, 以及是否要把新建控制台藏起来.

    Git Bash 在没有控制台窗口时, 再拉起 python.exe 这类原生程序会各自分配可见窗口.
    宿主已有窗口时让 Bash 继承; 否则新建控制台并隐藏, 让后代继承这块隐藏控制台.
    """
    if os.name != "nt":
        return 0, False
    flags = _CREATE_NEW_PROCESS_GROUP
    if console_window:
        return flags, False
    return flags | _CREATE_NEW_CONSOLE, True


def console_window() -> int:
    """当前进程的控制台窗口句柄. 没有窗口时为 0, POSIX 上恒为 0."""
    if os.name != "nt":
        return 0
    ctypes = import_module("ctypes")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.restype = ctypes.c_void_p
    handle = kernel32.GetConsoleWindow()
    return int(handle or 0)


def ensure_inheritable_console() -> bool:
    """保证宿主有可继承的控制台窗口, 供 Bash 及其原生后代附着.

    已有窗口时原样保留, 不隐藏用户正在用的终端. 没有窗口时分配一块并立刻隐藏,
    同时恢复标准输入输出句柄, 避免 AllocConsole 改掉服务进程的 stdio.
    """
    if os.name != "nt":
        return False
    with _console_lock:
        if console_window():
            return True
        _allocate_hidden_console()
        return bool(console_window())


def _allocate_hidden_console() -> None:
    ctypes = import_module("ctypes")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    saved = [kernel32.GetStdHandle(handle) for handle in _STD_HANDLES]
    allocated = bool(kernel32.AllocConsole())
    if not allocated:
        # 已附着无窗口控制台时 AllocConsole 会失败, 先脱离再分配带窗口的隐藏控制台.
        kernel32.FreeConsole()
        allocated = bool(kernel32.AllocConsole())
    if allocated:
        handle = console_window()
        if handle:
            user32.ShowWindow(handle, _SW_HIDE)
    for handle_id, handle in zip(_STD_HANDLES, saved, strict=True):
        kernel32.SetStdHandle(handle_id, handle)


@overload
def spawn(
    argv: Sequence[str], *, cwd: str | None = None, env: dict[str, str] | None = None
) -> subprocess.Popen[bytes]: ...


@overload
def spawn(
    argv: Sequence[str], *, cwd: str, env: dict[str, str], log: Path, grace: float
) -> AbstractAsyncContextManager[Poll]: ...


def spawn(
    argv: Sequence[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    log: Path | None = None,
    grace: float = 3,
) -> subprocess.Popen[bytes] | AbstractAsyncContextManager[Poll]:
    if log is not None:
        assert cwd is not None and env is not None
        return _command_tree(list(argv), cwd, env, log, grace)
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        creationflags=pipe_creationflags(),
    )


@asynccontextmanager
async def _command_tree(
    argv: list[str], cwd: str, env: dict[str, str], path: Path, grace: float
) -> AsyncGenerator[Poll]:
    if os.name == "nt":
        async with _windows_tree(argv, cwd, env, path, grace) as poll:
            yield poll
        return
    with path.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        yield lambda: process.returncode
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                os.killpg(process.pid, 0)
                await asyncio.sleep(0.03)
            os.killpg(process.pid, signal.SIGKILL)
        await asyncio.wait_for(process.wait(), timeout=grace)


@asynccontextmanager
async def _windows_tree(
    argv: list[str], cwd: str, env: dict[str, str], path: Path, grace: float
) -> AsyncGenerator[Poll]:
    jobs = import_module("win32job")
    processes = import_module("win32process")
    api = import_module("win32api")
    constants = import_module("win32con")
    crt = import_module("msvcrt")
    events = import_module("win32event")
    with contextlib.ExitStack() as stack:
        job = jobs.CreateJobObject(None, "")
        stack.callback(job.Close)
        limits = jobs.QueryInformationJobObject(job, jobs.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        jobs.SetInformationJobObject(job, jobs.JobObjectExtendedLimitInformation, limits)
        # 挂起启动, 在 Bash 有机会派生子进程之前加入 Job Object.
        with path.open("wb") as log, open(os.devnull, "rb") as null:
            startup = processes.STARTUPINFO()
            startup.dwFlags = constants.STARTF_USESTDHANDLES
            startup.hStdInput = crt.get_osfhandle(null.fileno())
            startup.hStdOutput = startup.hStdError = crt.get_osfhandle(log.fileno())
            os.set_inheritable(null.fileno(), True)
            os.set_inheritable(log.fileno(), True)
            ensure_inheritable_console()
            flags, hide_window = shell_creationflags(console_window=bool(console_window()))
            if hide_window:
                startup.dwFlags |= getattr(constants, "STARTF_USESHOWWINDOW", _STARTF_USESHOWWINDOW)
                startup.wShowWindow = getattr(constants, "SW_HIDE", _SW_HIDE)
            process, thread, _, _ = processes.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                True,
                constants.CREATE_SUSPENDED | flags,
                env,
                cwd,
                startup,
            )
            stack.callback(process.Close)
        try:
            jobs.AssignProcessToJobObject(job, process)
            processes.ResumeThread(thread)
        except BaseException:
            api.TerminateProcess(process, 1)
            raise
        finally:
            thread.Close()

        def poll() -> int | None:
            if events.WaitForSingleObject(process, 0) == events.WAIT_TIMEOUT:
                return None
            return int(processes.GetExitCodeProcess(process))

        try:
            yield poll
        finally:
            jobs.TerminateJobObject(job, 1)
            async with asyncio.timeout(grace):
                while jobs.QueryInformationJobObject(job, jobs.JobObjectBasicAccountingInformation)[
                    "ActiveProcesses"
                ]:
                    await asyncio.sleep(0.01)
