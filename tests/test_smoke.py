"""冒烟测试: 四个包可导入, 循环是异步生成器, 同步薄包装仍在, Agent 有只读状态面."""

import inspect

import agent
import ai
import app
import workspace
from agent.general import GeneralAgent
from agent.loop import run_loop, run_loop_sync
from agent.runtime import Runtime
from agent.runtime import Runtime as Agent
from ai.providers.faux import FauxStream


def test_import() -> None:
    names = {ai.__name__, agent.__name__, workspace.__name__, app.__name__}
    assert names == {"ai", "agent", "workspace", "app"}


def test_general_agent_is_the_product_shell() -> None:
    assert issubclass(GeneralAgent, Runtime)


def test_loop_is_async_generator() -> None:
    assert inspect.isasyncgenfunction(run_loop)
    assert callable(run_loop_sync)


def test_agent_state_surface_defaults() -> None:
    agent_instance = Agent(stream=FauxStream([]), provider="faux", model="faux-1", cwd=".")
    assert agent_instance.is_streaming is False
    assert agent_instance.streaming_message is None
    assert agent_instance.pending_tool_calls == frozenset()
    assert agent_instance.error_message is None
