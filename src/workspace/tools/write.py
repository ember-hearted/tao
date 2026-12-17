"""write 工具. 行为移植自 pi 的 tools/write.ts.

文件不存在就创建, 存在就整体覆盖; 父目录自动创建; 同目录原子替换, 保留已有文件的权限位.
成功文本回显调用方给的 path 原值, 与 pi 一致.
"""

from __future__ import annotations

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

from . import file_lock
from .file_io import atomic_write, run_file_operation
from .paths import resolve_to_cwd


class WriteTool:
    """把内容整体写进一个文件."""

    name = "write"
    timeout_seconds = 30.0
    label = "write"
    description = (
        "写文件. 文件不存在就创建, 存在就整体覆盖, 父目录自动创建. "
        "只用于新文件或整篇重写, 局部修改请用 edit."
    )
    prompt_snippet: str | None = "创建或整篇覆盖文件"
    prompt_guidelines: str | None = "write 只用于新文件或整篇重写.\n父目录会自动创建."
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "write"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "bytes": {"type": "number"},
            "duration_ms": {"type": "number"},
        },
    }
    parameters = JsonSchemaObject(
        properties={
            "path": {"type": "string", "description": "要写的文件路径, 相对或绝对"},
            "content": {"type": "string", "description": "写入文件的完整内容"},
        },
        required=("path", "content"),
        additional_properties=False,
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("write 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        return await run_file_operation(self._write, params, context)

    def _write(self, params: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_path = params.get("path")
        content = params.get("content")
        if not isinstance(raw_path, str) or not raw_path:
            raise RuntimeError("path must be a non-empty string")
        if not isinstance(content, str):
            raise RuntimeError("content must be a string")
        absolute = resolve_to_cwd(raw_path, context.cwd)
        signal = context.signal
        if getattr(signal, "aborted", False):
            raise RuntimeError("Operation aborted")
        started = time.monotonic()
        target = Path(absolute).resolve()
        data = content.encode("utf-8")
        with file_lock.lock_path(str(target)):
            if getattr(signal, "aborted", False):
                raise RuntimeError("Operation aborted")
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, data, signal)
        duration_ms = int((time.monotonic() - started) * 1000)
        return make_result(
            f"Successfully wrote to {raw_path}",
            structured_content={
                "path": absolute,
                "bytes": len(data),
                "duration_ms": duration_ms,
            },
            duration_ms=duration_ms,
        )
