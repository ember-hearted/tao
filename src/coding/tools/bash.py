"""bash 工具. 行为移植自 pi 的 tools/bash.ts 的本地执行部分.

移植: bash -lc 执行, stdout+stderr 合并, 每 100ms 的进度回调, 尾部截断,
超时与中止时杀进程树, 退出码语义, LEARN_* 会话环境变量注入.
没有移植: 后台进程追踪.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Literal, cast

from ai.message import JsonValue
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
    TruncationResult,
    format_size,
    truncate_tail,
)

MAX_TIMEOUT_SECONDS = 2_147_483.647
_UPDATE_INTERVAL_SECONDS = 0.1
_READ_CHUNK = 64 * 1024

_SESSION_ENV_NAMES = (
    "LEARN_SESSION_ID",
    "LEARN_SESSION_PROVIDER",
    "LEARN_SESSION_MODEL",
    "LEARN_WORKSPACE",
)

_NO_BASH = (
    "No bash shell found. Options:\n"
    "  1. Install Git for Windows: https://git-scm.com/download/win\n"
    "  2. Add your bash to PATH (Cygwin, MSYS2, etc.)\n"
    "  3. Set shellPath in settings.json\n"
)


class _Buffer:
    """读取线程写入, 主循环读取的字节缓冲."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._lock = threading.Lock()

    def extend(self, chunk: bytes) -> None:
        with self._lock:
            self._data.extend(chunk)

    def text(self) -> str:
        with self._lock:
            return _decode(bytes(self._data))


def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        process.kill()


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def _with_output(data: bytes, status: str) -> str:
    text = _decode(data)
    return f"{text}\n\n{status}" if text else status


def _save_full(text: str) -> str | None:
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix="learn-bash-",
            suffix=".log",
            delete=False,
            encoding="utf-8",
        ) as handle:
            handle.write(text)
            return handle.name
    except OSError:
        return None


def _notice(full: str, truncation: TruncationResult, path: str | None, text: str) -> str:
    """截断时追加的说明, 文本与 pi 的 formatOutput 对齐."""
    start_line = truncation.total_lines - truncation.output_lines + 1
    end_line = truncation.total_lines
    tail = f"Full output: {path}" if path else "Could not save the full output"
    if truncation.last_line_partial:
        last_line_bytes = len(text.split("\n")[-1].encode("utf-8"))
        return (
            f"\n\n[Showing last {format_size(truncation.output_bytes)} of line {start_line} "
            f"(line is {format_size(last_line_bytes)}). {tail}]"
        )
    if truncation.truncated_by == "lines":
        return f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines}. {tail}]"
    return (
        f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines} "
        f"({format_size(DEFAULT_MAX_BYTES)} limit). {tail}]"
    )


def _resolve_timeout(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RuntimeError("Invalid timeout: must be a finite number of seconds")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise RuntimeError("Invalid timeout: must be a finite number of seconds")
    if seconds > MAX_TIMEOUT_SECONDS:
        raise RuntimeError(f"Invalid timeout: maximum is {MAX_TIMEOUT_SECONDS} seconds")
    return seconds


def _session_env(context: ToolContext) -> dict[str, str]:
    """按 ToolContext 的会话字段注入环境. 字段为 None 时不注入."""
    env = os.environ.copy()
    for name in _SESSION_ENV_NAMES:
        env.pop(name, None)
    if context.session_id is not None:
        env["LEARN_SESSION_ID"] = context.session_id
    if context.provider is not None:
        env["LEARN_SESSION_PROVIDER"] = context.provider
    if context.model is not None:
        env["LEARN_SESSION_MODEL"] = context.model
    env["LEARN_WORKSPACE"] = context.cwd
    return env


def _drain(stream: object, buffer: _Buffer) -> None:
    # read1 返回当前可读的字节, 不会等满缓冲区; read 会等满或 EOF, 进度就没了.
    read1 = getattr(stream, "read1", None)
    read = read1 if callable(read1) else getattr(stream, "read", None)
    if not callable(read):
        return
    while True:
        chunk = cast(bytes, read(_READ_CHUNK))
        if not chunk:
            return
        buffer.extend(chunk)


class BashTool:
    """在当前工作目录执行一条 bash 命令."""

    name = "bash"
    label = "bash"
    description = (
        "在当前工作目录执行一条 bash 命令. 返回 stdout 与 stderr 的合并结果. "
        "输出截断到最后 2000 行或 50KB, 先到者截断, 完整输出会存到临时文件. "
        "可以给 timeout 秒数, 默认不超时."
    )
    prompt_snippet: str | None = "执行 bash 命令 (ls、grep、find 等)"
    prompt_guidelines: str | None = (
        "一次只跑一条命令, 输出是 stdout 与 stderr 的合并.\n会话信息在 LEARN_* 环境变量里."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "exec"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "output": {"type": "string"},
            "truncated": {"type": "boolean"},
            "exit_code": {"type": "number"},
            "wall_time_seconds": {"type": "number"},
            "duration_ms": {"type": "number"},
            "full_output_path": {
                "type": ["string", "null"],
                "description": "截断时才出现的完整输出文件路径; 可缺省",
            },
            "partial": {
                "type": "boolean",
                "description": "仅进度回调的中间结果; 终稿结果不含",
            },
        },
        "required": [],
    }
    parameters = JsonSchemaObject(
        properties={
            "command": {"type": "string", "description": "要执行的 shell 命令"},
            "timeout": {"type": "number", "description": "超时秒数, 可选, 默认不超时"},
        },
        required=("command",),
        additional_properties=False,
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("bash 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id
        command = params.get("command")
        if not isinstance(command, str) or not command:
            raise RuntimeError("command must be a non-empty string")
        timeout = _resolve_timeout(params.get("timeout"))
        cwd = context.cwd
        if not Path(cwd).is_dir():
            raise RuntimeError(
                f"Working directory does not exist: {cwd}\nCannot execute bash commands."
            )
        shell = shutil.which("bash")
        if shell is None:
            raise RuntimeError(_NO_BASH)
        signal = context.signal
        if getattr(signal, "aborted", False):
            raise RuntimeError("Operation aborted")
        update = on_update if on_update is not None else context.on_update

        started = time.monotonic()
        process = subprocess.Popen(
            [shell, "-lc", command],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_session_env(context),
        )
        buffer = _Buffer()
        reader = threading.Thread(
            target=_drain,
            args=(process.stdout, buffer),
            daemon=True,
        )
        reader.start()
        deadline = None if timeout is None else started + timeout
        aborted = False
        timed_out = False
        last_update = 0.0
        while process.poll() is None:
            now = time.monotonic()
            if getattr(signal, "aborted", False):
                aborted = True
                _kill(process)
                break
            if deadline is not None and now >= deadline:
                timed_out = True
                _kill(process)
                break
            if update is not None and now - last_update >= _UPDATE_INTERVAL_SECONDS:
                last_update = now
                partial = buffer.text()
                if partial:
                    update(
                        make_result(
                            truncate_tail(partial).content,
                            structured_content={"partial": True},
                            duration_ms=int((now - started) * 1000),
                        )
                    )
            time.sleep(0.02)
        process.wait()
        reader.join(timeout=5.0)
        text = buffer.text()

        if aborted:
            raise RuntimeError(_with_output(text.encode("utf-8"), "Command aborted")) from None
        if timed_out:
            seconds = f"{timeout:g}" if timeout is not None else "?"
            raise RuntimeError(
                _with_output(text.encode("utf-8"), f"Command timed out {seconds} seconds")
            ) from None

        exit_code = process.returncode
        if exit_code is None:
            raise RuntimeError("Command terminated without an exit code")
        truncation = truncate_tail(text)
        details: dict[str, JsonValue] | None = None
        display = text
        full_path: str | None = None
        if truncation.truncated:
            full_path = _save_full(text)
            display = truncation.content + _notice(text, truncation, full_path, text)
            details = {
                "truncation": truncation.as_details(),
                "fullOutputPath": full_path,
            }
        duration_ms = int((time.monotonic() - started) * 1000)
        structured: dict[str, JsonValue] = {
            "output": text,
            "truncated": truncation.truncated,
            "exit_code": exit_code,
            "wall_time_seconds": round(duration_ms / 1000.0, 3),
            "duration_ms": duration_ms,
        }
        if full_path is not None:
            structured["full_output_path"] = full_path
        if exit_code == 0:
            return make_result(
                display or "(no output)",
                details=details,
                structured_content=structured,
                duration_ms=duration_ms,
            )
        body = f"{display}\n\nCommand exited with code {exit_code}"
        return make_result(
            body,
            is_error=True,
            details=details,
            structured_content=structured,
            duration_ms=duration_ms,
        )
