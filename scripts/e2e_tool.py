"""真模型工具调用 e2e. 让模型自己决定读哪个文件.

跑法: `just e2e-tool` 或 `uv run python scripts/e2e_tool.py`.

密钥从 `~/.dsh/.credentials.yaml` 的 `refs` 段读, 只注入进程, 不打印也不落盘.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from agent.runtime import Runtime as Agent
from ai.event import (
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
)
from ai.message import TextContent
from ai.providers.registry import create_stream
from app.credentials import credentials_env
from app.main import resolve_model_selection
from workspace.tools.read import ReadTool
from workspace.tools.registry import ToolRegistry

PROVIDER, MODEL = resolve_model_selection(None, None)
WORKSPACE = Path(__file__).resolve().parent.parent


def describe(event: AgentEvent) -> str:
    if isinstance(event, MessageUpdate):
        return f'增量 "{event.delta}"'
    if isinstance(event, MessageStart):
        return f"消息开始 {event.message.role}"
    if isinstance(event, MessageEnd):
        return f"消息结束 {event.message.role}"
    if isinstance(event, ToolExecutionStart):
        return f"工具开始 {event.tool_name} {event.args}"
    if isinstance(event, ToolExecutionEnd):
        text = "".join(
            block.text for block in event.result.content if isinstance(block, TextContent)
        )
        first_line = text.splitlines()[0] if text else ""
        return f"工具结束 {event.tool_name} is_error={event.result.is_error} 首行={first_line}"
    return event.type


def main() -> None:
    stream = create_stream(provider=PROVIDER, model=MODEL, env=credentials_env(), timeout=60)
    registry = ToolRegistry()
    registry.add(ReadTool())
    agent = Agent(
        stream=stream,
        provider=PROVIDER,
        model=MODEL,
        system=(
            "你是测试助手. 回答前必须先用 read 工具看文件, 不要凭记忆猜内容. "
            "工作目录里只有 read 工具可用."
        ),
        tools=registry.tools(),
        cwd=str(WORKSPACE),
    )
    prompt = "用 read 工具读 src/ai/tool.py 的前 15 行, 然后用一句话概括它定义了什么."

    async def run() -> None:
        async for event in agent.run(prompt):
            print(describe(event))

    asyncio.run(run())
    print(f"消息条数 {len(agent.messages)}")


if __name__ == "__main__":
    main()
