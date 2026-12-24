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
        "Write a file. Creates the file if missing, otherwise overwrites the whole file, and "
        "creates parent directories automatically. "
        "Use only for new files or full rewrites; use edit for partial changes. "
        "Set temporary=true for exploration scripts to write automatically under ./temp/."
    )
    prompt_snippet: str | None = "Create or fully overwrite a file"
    prompt_guidelines: str | None = (
        "Use write only for new files or full rewrites.\n"
        "Parent directories are created automatically."
    )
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
            "path": {"type": "string", "description": "File path to write, relative or absolute"},
            "content": {"type": "string", "description": "Full content to write to the file"},
            "temporary": {
                "type": "boolean",
                "description": "Set true for exploration files; path is relative to ./temp/",
            },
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
        temporary = params.get("temporary", False)
        if not isinstance(temporary, bool):
            return make_result("temporary 必须是布尔值", is_error=True)
        if temporary:
            relative = Path(raw_path)
            if relative.anchor or ".." in relative.parts:
                return make_result("探索文件需使用相对路径", is_error=True)
            if relative.parts[:1] != ("temp",):
                raw_path = str(Path("temp") / relative)
        absolute = resolve_to_cwd(raw_path, context.workspace_root())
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
