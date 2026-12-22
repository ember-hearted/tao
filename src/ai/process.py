"""运行时进程入口. 管道用于交互, 写日志的命令退出上下文时回收整个进程组."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import subprocess
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from importlib import import_module
from pathlib import Path
from typing import overload

from .providers.config import ProviderError, load_providers

type Poll = Callable[[], int | None]


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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
        creationflags=_NO_WINDOW,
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
            process, thread, _, _ = processes.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                True,
                constants.CREATE_SUSPENDED | _NO_WINDOW,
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
