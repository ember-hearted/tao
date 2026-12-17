"""A1 演示. 打印一次含工具调用的 run 的事件序列.

跑法: `just dev` 或 `uv run python scripts/demo_a1.py`.

剧本两轮: 第一轮要求调用 echo, 第二轮给出结论.
事件按 event.py 模块文档的顺序出现, 这就是 A1 的检查点.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from agent.loop import ToolExecutionMode
from ai.event import (
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
)
from ai.message import JsonValue, TextContent, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)
from runtime.runtime import Runtime as Agent


class EchoTool:
    """最小只读工具, 把参数原样退回."""

    name = "echo"
    label = "回声"
    description = "把输入原样退回来."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = "echo 回声"
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={"text": {"type": "string"}}, required=("text",))

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return dict(args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        text = params.get("text")
        return ToolResult(content=[TextContent(text=text if isinstance(text, str) else "")])


def describe(event: AgentEvent) -> str:
    """一行一个事件, 带上最要紧的负载."""
    if isinstance(event, MessageStart | MessageEnd):
        return f"{event.type} {event.message.role}"
    if isinstance(event, MessageUpdate):
        return f'{event.type} "{event.delta}"'
    if isinstance(event, ToolExecutionStart):
        return f"{event.type} {event.tool_name}({event.args})"
    if isinstance(event, ToolExecutionUpdate):
        return f"{event.type} {event.tool_name} partial"
    if isinstance(event, ToolExecutionEnd):
        return f"{event.type} {event.tool_name} is_error={event.result.is_error}"
    return event.type


async def collect(agent: Agent, text: str) -> AsyncIterator[AgentEvent]:
    async for event in agent.run(text):
        yield event


async def main() -> None:
    call = ToolCall(id="call_1", name="echo", arguments={"text": "hi"})
    stream = FauxStream(
        [
            FauxStep(text="我先回声.", tool_calls=(call,), stop_reason="toolUse"),
            FauxStep(text="好了."),
        ]
    )
    agent = Agent(
        stream=stream,
        provider="faux",
        model="faux-1",
        system="你是演示用的助手.",
        tools={"echo": EchoTool()},
        cwd=".",
    )
    async for event in collect(agent, "回声一下"):
        print(describe(event))
    print(f"请求次数 {len(stream.requests)}, 消息条数 {len(agent.messages)}")


if __name__ == "__main__":
    asyncio.run(main())
