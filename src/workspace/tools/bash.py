"""带执行期限的 Bash. 子进程直接写日志, 读取尾部不依赖管道 EOF."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Literal, cast

from ai.message import JsonValue
from ai.process import spawn, tool_environment
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)

from .truncate import (
    DEFAULT_MAX_BYTES,
    truncate_tail,
)

MAX_TIMEOUT_SECONDS = 1800.0
_UPDATE_INTERVAL_SECONDS = 0.1
# 刚启动时密一点轮询, 短命令的退出能尽快被看到; 过了这段时间再放宽, 免得长命令空转.
_POLL_FINE_SECONDS = 0.002
_POLL_COARSE_SECONDS = 0.03
_POLL_FINE_WINDOW_SECONDS = 1.0

_SESSION_ENV_NAMES = (
    "TAO_SESSION_ID",
    "TAO_SESSION_PROVIDER",
    "TAO_SESSION_MODEL",
    "TAO_WORKSPACE",
)

_NO_BASH = (
    "No bash shell found. Options:\n"
    "  1. Install Git for Windows: https://git-scm.com/download/win\n"
    "  2. Add your bash to PATH (Cygwin, MSYS2, etc.)\n"
    "  3. Set TAO_BASH_PATH to your bash executable\n"
)

_WINDOWS_BASH_PATHS = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)


def find_bash() -> str | None:
    """按固定顺序找 bash: TAO_BASH_PATH、PATH、Windows 标准安装位置、Git 旁边."""
    override = os.environ.get("TAO_BASH_PATH")
    if override and Path(override).is_file():
        return override
    found = shutil.which("bash")
    if found:
        return found
    if sys.platform != "win32":
        return None
    for candidate in _WINDOWS_BASH_PATHS:
        if Path(candidate).is_file():
            return candidate
    git = shutil.which("git")
    if git:
        sibling = Path(git).parent.parent / "bin" / "bash.exe"
        if sibling.is_file():
            return str(sibling)
    return None


def _seconds(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not 0 < value <= 2_147_483.647
    ):
        raise ValueError("Invalid timeout: must be a positive finite number of seconds")
    return float(value)


def _tail(path: Path) -> tuple[str, bool]:
    with path.open("rb") as file:
        offset = max(0, file.seek(0, os.SEEK_END) - DEFAULT_MAX_BYTES)
        file.seek(offset)
        data = file.read(DEFAULT_MAX_BYTES)
    if offset:
        while data and data[0] & 0xC0 == 0x80:
            data = data[1:]
    return data.decode("utf-8", "replace"), bool(offset)


def _session_env(context: ToolContext) -> dict[str, str]:
    """按 ToolContext 的会话字段注入环境. 字段为 None 时不注入."""
    env = tool_environment()
    env.update({"NO_COLOR": "1", "TERM": "dumb", "PAGER": "cat", "GIT_PAGER": "cat"})
    for name in _SESSION_ENV_NAMES:
        env.pop(name, None)
    if context.session_id is not None:
        env["TAO_SESSION_ID"] = context.session_id
    if context.provider is not None:
        env["TAO_SESSION_PROVIDER"] = context.provider
    if context.model is not None:
        env["TAO_SESSION_MODEL"] = context.model
    root = context.workspace_root()
    env["TAO_WORKSPACE"] = root
    env["TAO_TEMP_DIR"] = str(Path(root).absolute() / "temp")
    return env


class BashTool:
    """在当前工作目录执行一条 bash 命令."""

    name = "bash"
    supports_background = True
    manages_timeout = True
    label = "bash"
    description = (
        "Run commands such as builds and tests. Prefer the dedicated tools for reading files, "
        "finding, searching, and listing directories. "
        "Run one bash command in the current working directory and return the merged stdout and "
        "stderr. Output is truncated to the last 2000 lines or 50KB, whichever comes first, and "
        "the full output is saved to a temporary file. timeout is required on every call and sets "
        "the time limit in seconds. "
        "Long-running commands may return a job_id; read it with job_output instead of rerunning."
    )
    prompt_snippet: str | None = "Run commands that dedicated build and test tools do not cover"
    prompt_guidelines: str | None = (
        "Run one command at a time; output merges stdout and stderr.\n"
        "The temporary directory is $TAO_TEMP_DIR; create it when needed."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "exec"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "status": {"type": "string"},
            "output": {"type": "string"},
            "truncated": {"type": "boolean"},
            "exit_code": {"type": "number"},
            "wall_time_seconds": {"type": "number"},
            "duration_ms": {"type": "number"},
            "full_output_path": {
                "type": ["string", "null"],
                "description": (
                    "Path to the full output file, only present when truncated; may be omitted"
                ),
            },
            "partial": {
                "type": "boolean",
                "description": (
                    "Intermediate result only for progress callbacks; "
                    "the final result does not include it"
                ),
            },
        },
        "required": [],
    }

    def __init__(
        self,
        *,
        execution_timeout: float = 300,
        max_execution_timeout: float = MAX_TIMEOUT_SECONDS,
        kill_grace_period: float = 3,
    ) -> None:
        self.max_execution_timeout = _seconds(max_execution_timeout)
        self.execution_timeout = min(_seconds(execution_timeout), self.max_execution_timeout)
        self.kill_grace_period = _seconds(kill_grace_period)
        self.parameters = JsonSchemaObject(
            properties={
                "command": {"type": "string", "description": "The shell command to run"},
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "Return a job id immediately; requires the host to enable background jobs"
                    ),
                },
                "timeout": {
                    "type": "number",
                    "description": (
                        "Time limit in seconds. Pass it on every call; values above "
                        f"{self.max_execution_timeout:g} are capped."
                    ),
                },
            },
            required=("command", "timeout"),
            additional_properties=False,
        )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("bash 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    def timeouts(self, params: dict[str, JsonValue]) -> tuple[float, float]:
        requested = params.get("timeout")
        soft = (
            self.execution_timeout
            if requested is None
            else min(_seconds(requested), self.max_execution_timeout)
        )
        return soft, self.max_execution_timeout

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id
        if params.get("run_in_background"):
            raise ValueError("当前宿主没有后台任务管理器")
        command = params.get("command")
        if not isinstance(command, str) or not command:
            raise RuntimeError("command must be a non-empty string")
        soft, _hard = self.timeouts(params)
        timeout = context.deadline.seconds if context.deadline is not None else soft
        cwd = context.workspace_root()
        if not Path(cwd).is_dir():
            raise RuntimeError(
                f"Working directory does not exist: {cwd}\nCannot execute bash commands."
            )
        shell = find_bash()
        if shell is None:
            raise RuntimeError(_NO_BASH)
        argv = [shell, "--noprofile", "--norc", "-c", command]
        if context.wrap_argv is not None:
            argv = context.wrap_argv(argv)
        signal = context.signal
        if getattr(signal, "aborted", False):
            raise RuntimeError("Operation aborted")
        update = on_update if on_update is not None else context.on_update

        started = time.monotonic()
        deadline = started + timeout
        keep = False
        with tempfile.NamedTemporaryFile(prefix="tao-bash-", suffix=".log", delete=False) as log:
            path = Path(log.name)
        try:
            last_size = 0
            last_update = started - _UPDATE_INTERVAL_SECONDS
            reason = ""
            async with spawn(
                argv,
                cwd=cwd,
                env=_session_env(context),
                log=path,
                grace=self.kill_grace_period,
            ) as poll:
                while (exit_code := poll()) is None:
                    now = time.monotonic()
                    if signal.aborted:
                        reason = "Command aborted"
                        break
                    if now >= deadline:
                        reason = f"Command timed out {timeout:g} seconds"
                        break
                    if update is not None and now - last_update >= _UPDATE_INTERVAL_SECONDS:
                        last_update = now
                        size = path.stat().st_size
                        if size != last_size:
                            last_size = size
                            partial, _ = _tail(path)
                            update(
                                make_result(
                                    truncate_tail(partial).content,
                                    structured_content={"partial": True},
                                    duration_ms=int((now - started) * 1000),
                                )
                            )
                    interval = (
                        _POLL_FINE_SECONDS
                        if now - started < _POLL_FINE_WINDOW_SECONDS
                        else _POLL_COARSE_SECONDS
                    )
                    await asyncio.sleep(min(interval, deadline - now))
            text, clipped = _tail(path)
            truncation = truncate_tail(text)
            duration_ms = int((time.monotonic() - started) * 1000)
            output = truncation.content
            display = output
            details: dict[str, JsonValue] | None = None
            keep = clipped or truncation.truncated
            structured: dict[str, JsonValue] = {
                "output": output,
                "truncated": keep,
                "exit_code": exit_code,
                "wall_time_seconds": duration_ms / 1000,
                "duration_ms": duration_ms,
                "timeout": timeout,
            }
            if keep:
                full = str(path)
                structured["full_output_path"] = full
                info = truncation.as_details()
                if clipped:
                    info.update(
                        {
                            "truncated": True,
                            "truncatedBy": "bytes",
                            "totalBytes": path.stat().st_size,
                            "totalLines": None,
                        }
                    )
                    notice = f"Showing last {truncation.output_bytes} bytes"
                else:
                    first = truncation.total_lines - truncation.output_lines + 1
                    total = truncation.total_lines
                    notice = f"Showing lines {first}-{total} of {total}"
                details = {"truncation": info, "fullOutputPath": full}
                display += f"\n\n[{notice}. Full output: {full}]"
            if reason:
                message = f"{display}\n\n{reason}" if display else reason
                if reason.startswith("Command timed out"):
                    raise CommandTimeout(message)
                raise RuntimeError(message)
            if exit_code != 0:
                display += f"\n\nCommand exited with code {exit_code}"
            return make_result(
                display or "(no output)",
                is_error=exit_code != 0,
                details=details,
                structured_content=structured,
                duration_ms=duration_ms,
            )
        finally:
            if not keep:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)


class CommandTimeout(RuntimeError, TimeoutError):
    """命令的执行期限已到, 与用户取消分开上报."""


__all__ = ("MAX_TIMEOUT_SECONDS", "BashTool", "CommandTimeout", "find_bash")
