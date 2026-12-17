"""真模型写类工具 e2e. 让模型自己走 write -> edit -> bash 三步.

跑法: `just e2e-write`.
工作目录是临时目录, 不污染仓库. 密钥只从凭据文件的 refs 段注入进程.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from agent.permissions import Permissions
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
from workspace.tools.bash import BashTool
from workspace.tools.edit import EditTool
from workspace.tools.read import ReadTool
from workspace.tools.registry import ToolRegistry
from workspace.tools.write import WriteTool

PROVIDER, MODEL = resolve_model_selection(None, None)
PROMPT = (
    "在工作目录里按顺序完成三件事, 每步都必须真的调用工具, 不要凭记忆: "
    "1) 用 write 创建 note.txt, 内容两行: hello 和 world; "
    "2) 用 edit 把 world 改成 tao; "
    "3) 用 bash 执行 cat note.txt 确认结果. "
    "最后用一句话报告文件现在的内容."
)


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
    registry = ToolRegistry()
    for tool in (ReadTool(), WriteTool(), EditTool(), BashTool()):
        registry.add(tool)
    with tempfile.TemporaryDirectory() as workspace:
        agent = Agent(
            stream=create_stream(provider=PROVIDER, model=MODEL, env=credentials_env(), timeout=90),
            provider=PROVIDER,
            model=MODEL,
            system="你是测试助手. 只做用户要求的三步, 每步都用工具.",
            tools=registry.tools(),
            cwd=workspace,
            permissions=Permissions(mode="allow"),
        )

        async def run() -> None:
            async for event in agent.run(PROMPT):
                print(describe(event))

        asyncio.run(run())
        note = Path(workspace) / "note.txt"
        print(f"文件存在={note.exists()}")
        if note.exists():
            print(f"文件内容={note.read_text(encoding='utf-8')!r}")
        print(f"消息条数 {len(agent.messages)}")


if __name__ == "__main__":
    main()
