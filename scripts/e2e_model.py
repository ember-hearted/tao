"""真模型 e2e. 跑一次单轮对话, 只出文本, 不碰工具.

跑法: `just e2e` 或 `uv run python scripts/e2e_model.py`.

供应商与模型走缺省解析 (DEFAULT_PROVIDER/DEFAULT_MODEL 不在 models.json 里时回退),
元数据来自 providers/models.json.
密钥从 `~/.dsh/.credentials.yaml` 的 `refs` 段读, 只注入进程, 不打印也不落盘.
"""

from __future__ import annotations

import asyncio

from ai.event import AgentEvent, MessageEnd, MessageStart, MessageUpdate
from ai.providers.registry import create_stream
from app.credentials import credentials_env
from app.main import resolve_model_selection
from runtime.runtime import Runtime as Agent

PROVIDER, MODEL = resolve_model_selection(None, None)
PROMPT = "用一句话说明你是哪个模型."


def describe(event: AgentEvent) -> str:
    if isinstance(event, MessageUpdate):
        return f'增量 "{event.delta}"'
    if isinstance(event, MessageStart):
        return f"消息开始 {event.message.role}"
    if isinstance(event, MessageEnd):
        return f"消息结束 {event.message.role}"
    return event.type


async def main() -> None:
    stream = create_stream(provider=PROVIDER, model=MODEL, env=credentials_env(), timeout=60)
    agent = Agent(
        stream=stream,
        provider=PROVIDER,
        model=MODEL,
        system="你是测试助手, 回答控制在两句话内.",
    )
    async for event in agent.run(PROMPT):
        print(describe(event))
    print(f"消息条数 {len(agent.messages)}")


if __name__ == "__main__":
    asyncio.run(main())
