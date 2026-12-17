"""真模型会话 e2e. 两次运行同一个会话文件, 验证跨进程续跑.

跑法: `just e2e-session <会话文件> "<问题>"`, 连跑两次.
第二次启动时会从磁盘读回上一轮的历史, 再追加新的两轮.
"""

from __future__ import annotations

import asyncio
import sys

from ai.event import AgentEvent, MessageEnd, MessageStart, MessageUpdate
from ai.providers.registry import create_stream
from app.credentials import credentials_env
from app.main import resolve_model_selection
from runtime.runtime import Runtime as Agent
from runtime.session import SessionStore

PROVIDER, MODEL = resolve_model_selection(None, None)


def describe(event: AgentEvent) -> str:
    if isinstance(event, MessageUpdate):
        return f'增量 "{event.delta}"'
    if isinstance(event, MessageStart):
        return f"消息开始 {event.message.role}"
    if isinstance(event, MessageEnd):
        return f"消息结束 {event.message.role}"
    return event.type


async def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print('用法: just e2e-session <会话文件> "<问题>"')
        return 2
    path, question = argv[1], argv[2]
    store = SessionStore(path, cwd=".")
    history = len(store.messages())
    print(f"启动时会话里有 {history} 条消息")
    agent = Agent(
        stream=create_stream(provider=PROVIDER, model=MODEL, env=credentials_env(), timeout=60),
        provider=PROVIDER,
        model=MODEL,
        system="你是测试助手, 回答一句话即可.",
        session=store,
    )
    async for event in agent.run(question):
        print(describe(event))
    print(f"这次 run 之后有 {len(agent.messages)} 条消息")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv)))
