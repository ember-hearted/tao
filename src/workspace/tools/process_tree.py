"""一条命令一个进程组. 退出上下文时回收整组, 包括仍持有输出文件的后代."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path

type Poll = Callable[[], int | None]


@asynccontextmanager
async def command_tree(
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
            os.set_handle_inheritable(int(startup.hStdInput), True)
            os.set_handle_inheritable(int(startup.hStdOutput), True)
            process, thread, _, _ = processes.CreateProcess(
                argv[0],
                subprocess.list2cmdline(argv),
                None,
                None,
                True,
                constants.CREATE_SUSPENDED | constants.CREATE_NO_WINDOW,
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
