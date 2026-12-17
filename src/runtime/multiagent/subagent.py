"""subagent 工具. 派生一个后台子代理, 立即返回全名, 收尾时父会话收到通知.

参数与 pi 的 subagent 同形: task 必填, name 可缺省(管理器自动起名),
mode 取 spawn(空会话)或 fork(复制父分支), preset 选管理器里登记的具名配置.
执行面只认一个结构协议, 真实管理器由调用方注入; 本模块只按形状调用,
不导入管理器实现.
"""

from __future__ import annotations

from typing import Literal, Protocol, cast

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

# 派生方式. 与 runtime.agents 的 SpawnMode 形状相同, 靠结构对上, 不直接导入.
type SpawnMode = Literal["spawn", "fork"]

_SPAWN_MODES: tuple[SpawnMode, ...] = ("spawn", "fork")


class SubagentSpawner(Protocol):
    """subagent 工具需要的管理器形状. 实现由调用方注入."""

    async def spawn(
        self,
        *,
        task: str,
        name: str | None = None,
        mode: SpawnMode = "spawn",
        preset: str | None = None,
    ) -> str: ...


class SubagentTool:
    """派生后台子代理. 工具只在派生成功时返回名字, 不等子代理跑完."""

    name = "subagent"
    label = "subagent"
    description = (
        "派生一个后台子代理去独立完成一项任务. 立即返回子代理全名, 不阻塞当前轮次. "
        "子代理成功, 失败或中止后, 父会话会收到一条 source=subagent 的用户消息, "
        "带名字, 状态与输出摘要."
    )
    prompt_snippet: str | None = "派一个子代理在独立上下文里跑任务"
    prompt_guidelines: str | None = (
        "Spawn a subagent for an independent task. It runs in the background and "
        "notifies the parent session when done; do not wait for it in this turn."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "exec"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "mode": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": ["name", "mode", "status"],
    }
    parameters = JsonSchemaObject(
        properties={
            "task": {"type": "string", "description": "交给子代理的完整任务文本"},
            "name": {
                "type": "string",
                "description": "子代理短名, 可缺省; 小写字母开头, 只含小写字母数字连字符",
            },
            "mode": {
                "type": "string",
                "enum": ["spawn", "fork"],
                "description": "spawn 建空会话, fork 复制父会话当前分支前缀",
            },
            "preset": {
                "type": "string",
                "description": "管理器里登记的具名配置, 可缺省; 决定子代理的工具与权限",
            },
        },
        required=("task",),
        additional_properties=False,
    )

    def __init__(self, spawner: SubagentSpawner) -> None:
        self._spawner = spawner

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("subagent 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        task = _required_text(params, "task")
        name = _optional_text(params, "name")
        mode = _spawn_mode(params.get("mode"))
        preset = _optional_text(params, "preset")
        try:
            child = await self._spawner.spawn(
                task=task,
                name=name,
                mode=mode,
                preset=preset,
            )
        except Exception as error:  # 派生器是进程内协作者; 拒绝与配置失败都转成错误结果
            return make_result(str(error), is_error=True)
        return make_result(
            f"spawned {child}",
            structured_content={"name": child, "mode": mode, "status": "running"},
        )


def _required_text(params: dict[str, JsonValue], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} 必须是非空字符串")
    return value


def _optional_text(params: dict[str, JsonValue], key: str) -> str | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} 必须是非空字符串")
    return value


def _spawn_mode(value: JsonValue) -> SpawnMode:
    if value is None:
        return "spawn"
    if not isinstance(value, str) or value not in _SPAWN_MODES:
        raise ValueError("mode 只能是 spawn 或 fork")
    return value


__all__ = ("SubagentSpawner", "SubagentTool")
