"""中止标记按轮复位: 运行中 abort 后, 下一次 run 不能继承中止状态."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator

from agent.agent import Agent, ManualAbort
from ai.event import AgentEvent, MessageUpdate
from ai.message import TextContent
from ai.providers.faux import FauxStep, FauxStream


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


class AbortResetTest(unittest.TestCase):
    def test_manual_abort_reset_clears_flag(self) -> None:
        signal = ManualAbort()
        signal.abort()
        self.assertTrue(signal.aborted)
        signal.reset()
        self.assertFalse(signal.aborted)

    def test_abort_during_run_does_not_stick_to_next_run(self) -> None:
        stream = FauxStream([FauxStep(text="被打断的回答"), FauxStep(text="第二轮的回复")])
        agent = Agent(stream=stream, provider="faux", model="faux-1")

        async def first_run() -> None:
            async for event in agent.run("第一轮"):
                if isinstance(event, MessageUpdate):
                    await agent.abort()

        asyncio.run(first_run())
        self.assertEqual(agent.error_message, "已中止")

        asyncio.run(collect(agent.run("第二轮")))
        self.assertFalse(agent.aborted)
        self.assertIsNone(agent.error_message)
        last = agent.messages[-1]
        texts = [block.text for block in last.content if isinstance(block, TextContent)]
        self.assertEqual(texts, ["第二轮的回复"])


if __name__ == "__main__":
    unittest.main()
