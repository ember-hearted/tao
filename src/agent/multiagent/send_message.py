"""send_message 工具. 给一个已存在的子代理投递一句话.

管理端按忙闲决定投递方式: 正在跑就 steer, 空闲就 follow_up 并唤醒, 已收尾或
离线就从描述符冷恢复 Runtime 再投递. 执行面只认一个结构协议, 真实管理器由
调用方注入; 本模块只按形状调用, 不导入管理器实现.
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


class SubagentMessenger(Protocol):
    """send_message 工具需要的管理器形状. 实现由调用方注入."""

    async def send_message(self, *, name: str, text: str) -> str: ...


class SendMessageTool:
    """给一个后台子代理投递消息, 返回它被怎么投递的."""

    name = "send_message"
    label = "send_message"
    description = (
        "Deliver a message to an existing subagent. Steers it while it is running, wakes "
        "it with a follow-up while idle, and cold-restores it when finished or offline. "
        "Target the full name from list_agents."
    )
    prompt_snippet: str | None = "Send a message to a subagent"
    prompt_guidelines: str | None = (
        "Message an existing subagent by full name. Running agents get the text "
        "after their current tool batch; finished agents are restored and woken."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "exec"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "delivery": {"type": "string"},
        },
        "required": ["name", "delivery"],
    }
    parameters = JsonSchemaObject(
        properties={
            "target": {
                "type": "string",
                "description": "Full subagent name, for example lead/scout; see list_agents",
            },
            "text": {"type": "string", "description": "Full text to deliver to the subagent"},
        },
        required=("target", "text"),
        additional_properties=False,
    )

    def __init__(self, messenger: SubagentMessenger) -> None:
        self._messenger = messenger

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("send_message 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        target = _required_text(params, "target")
        text = _required_text(params, "text")
        try:
            delivery = await self._messenger.send_message(name=target, text=text)
        except Exception as error:  # 投递器是进程内协作者; 拒绝与配置失败都转成错误结果
            return make_result(str(error), is_error=True)
        return make_result(
            f"{delivery} {target}",
            structured_content={"name": target, "delivery": delivery},
        )


def _required_text(params: dict[str, JsonValue], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} 必须是非空字符串")
    return value


__all__ = ("SendMessageTool", "SubagentMessenger")
