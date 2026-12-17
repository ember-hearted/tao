"""思考档位端到端自检.

覆盖六件事:

1. Runtime 的档位透传到 StreamRequest, Agent 的只读 property 与 run 覆盖.
2. openai._payload 的档位映射: medium, off, 无档位表, 未知档位, 自定义字段名.
3. 档位变更落 model/thinking 事件, 重开会话可恢复.
4. set_thinking_level 只追加事件, 不改历史, 同值不重复写.
5. request/header 载荷带档位, 旧载荷缺字段按 None 解码.
6. app print/run 的 --thinking 选项与 --help.

不联网, 不写真实密钥.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import unittest
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent.agent import Agent
from ai.event import AgentEvent
from ai.message import Message, UserMessage
from ai.providers.config import Compat, ModelInfo, ProviderError
from ai.providers.faux import FauxStep, FauxStream
from ai.providers.openai import _payload
from ai.stream import StreamFn, StreamRequest
from app.main import build_parser, main
from app.print_mode import PrintOptions
from app.repl import ReplOptions
from runtime.projection import RequestHeader
from runtime.runtime import Runtime
from runtime.session import SessionStore


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def build(
    stream: StreamFn,
    *,
    session: SessionStore | None = None,
    thinking_level: str | None = None,
) -> Runtime:
    return Runtime(
        stream=stream,
        provider="faux",
        model="faux-1",
        system="你是测试助手.",
        session=session,
        thinking_level=thinking_level,
    )


def model_with(
    efforts: Mapping[str, str | None] | None,
    *,
    field: str | None = "reasoning_effort",
) -> ModelInfo:
    return ModelInfo(
        id="m-1",
        context_window=8_000,
        max_output=1_024,
        reasoning_efforts=efforts,
        compat=Compat(reasoning_effort_field=field),
    )


def request_with(level: str | None) -> StreamRequest:
    messages: list[Message] = [UserMessage(content="嗨", timestamp=1)]
    return StreamRequest(messages=messages, tools=[], thinking_level=level)


def headers(store: SessionStore) -> list[RequestHeader]:
    return [
        RequestHeader.from_dict(event.payload)
        for event in store.events()
        if event.type == "request/header"
    ]


class PayloadMappingTest(unittest.TestCase):
    def test_medium_maps_to_reasoning_effort(self) -> None:
        model = model_with({"off": None, "low": "low", "medium": "medium", "high": "high"})
        payload = _payload(request_with("medium"), model)
        self.assertEqual(payload["reasoning_effort"], "medium")

    def test_custom_field_name_is_used(self) -> None:
        model = model_with({"medium": "medium"}, field="reasoning")
        payload = _payload(request_with("medium"), model)
        self.assertEqual(payload["reasoning"], "medium")
        self.assertNotIn("reasoning_effort", payload)

    def test_off_and_missing_level_omit_the_field(self) -> None:
        model = model_with({"off": None, "medium": "medium"})
        self.assertNotIn("reasoning_effort", _payload(request_with("off"), model))
        self.assertNotIn("reasoning_effort", _payload(request_with(None), model))

    def test_model_without_table_ignores_the_level(self) -> None:
        payload = _payload(request_with("high"), model_with(None))
        self.assertNotIn("reasoning_effort", payload)

    def test_unknown_level_raises_provider_error(self) -> None:
        model = model_with({"low": "low"})
        with self.assertRaises(ProviderError) as caught:
            _payload(request_with("high"), model)
        self.assertIn("m-1", str(caught.exception))
        self.assertIn("high", str(caught.exception))

    def test_field_off_omits_even_a_mapped_value(self) -> None:
        model = model_with({"medium": "medium"}, field=None)
        payload = _payload(request_with("medium"), model)
        self.assertNotIn("reasoning_effort", payload)


class RuntimeThinkingTest(unittest.TestCase):
    def test_level_flows_from_runtime_to_stream_request(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        runtime = build(stream, thinking_level="medium")
        self.assertEqual(runtime.thinking_level, "medium")
        asyncio.run(collect(runtime.run("问")))
        self.assertEqual(stream.requests[0].thinking_level, "medium")

    def test_memory_mode_change_reaches_next_request(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        runtime = build(stream)
        self.assertIsNone(runtime.thinking_level)
        runtime.set_thinking_level("low")
        self.assertEqual(runtime.thinking_level, "low")
        asyncio.run(collect(runtime.run("问")))
        self.assertEqual(stream.requests[0].thinking_level, "low")

    def test_agent_property_and_run_override(self) -> None:
        stream = FauxStream([FauxStep(text="好"), FauxStep(text="再")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            thinking_level="low",
        )
        self.assertEqual(agent.thinking_level, "low")
        asyncio.run(collect(agent.run("一")))
        self.assertEqual(stream.requests[0].thinking_level, "low")
        asyncio.run(collect(agent.run("二", thinking_level="high")))
        self.assertEqual(agent.thinking_level, "high")
        self.assertEqual(stream.requests[1].thinking_level, "high")


class SessionThinkingTest(unittest.TestCase):
    def test_change_is_persisted_and_restored(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            store = SessionStore(path, cwd=tmp)
            stream = FauxStream([FauxStep(text="好")])
            runtime = build(stream, session=store)
            runtime.set_thinking_level("high")
            asyncio.run(collect(runtime.run("问")))
            self.assertEqual(store.last_thinking_level(), "high")
            self.assertEqual(stream.requests[0].thinking_level, "high")

            resumed_stream = FauxStream([FauxStep(text="好")])
            resumed = build(resumed_stream, session=SessionStore(path, cwd=tmp))
            self.assertEqual(resumed.thinking_level, "high")
            asyncio.run(collect(resumed.run("再问")))
            self.assertEqual(resumed_stream.requests[0].thinking_level, "high")

    def test_set_thinking_level_only_appends_events(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            store = SessionStore(path, cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="好")]), session=store)
            asyncio.run(collect(runtime.run("问")))
            before_lines = path.read_text(encoding="utf-8").splitlines()
            before_messages = list(runtime.messages)
            before_entries = len(store.entries())

            runtime.set_thinking_level("low")
            runtime.set_thinking_level("high")

            after_lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(after_lines[: len(before_lines)], before_lines)
            self.assertEqual(len(store.entries()), before_entries + 2)
            self.assertEqual(runtime.messages, before_messages)
            self.assertEqual(store.last_thinking_level(), "high")
            runtime.set_thinking_level("high")
            self.assertEqual(len(store.entries()), before_entries + 2)

    def test_model_change_records_current_level(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "s.jsonl", cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="好")]), session=store)
            runtime.set_thinking_level("high")
            runtime.set_model("faux", "faux-2")
            self.assertEqual(store.last_model(), ("faux", "faux-2"))
            self.assertEqual(store.last_thinking_level(), "high")

    def test_last_thinking_level_folds_model_and_thinking_events(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "s.jsonl", cwd=tmp)
            self.assertIsNone(store.last_thinking_level())
            store.append_model_change("faux", "faux-2", thinking_level="low")
            self.assertEqual(store.last_thinking_level(), "low")
            store.append_thinking_level_change("high")
            self.assertEqual(store.last_thinking_level(), "high")
            store.append_model_change("faux", "faux-3")
            self.assertEqual(store.last_thinking_level(), "high")


class HeaderThinkingTest(unittest.TestCase):
    def test_header_carries_level_and_round_trips(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "s.jsonl", cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="好")]), session=store)
            runtime.set_thinking_level("medium")
            asyncio.run(collect(runtime.run("问")))

            header = headers(store)[-1]
            self.assertEqual(header.thinking_level, "medium")
            payload = header.to_dict()
            self.assertEqual(payload["thinking_level"], "medium")
            self.assertEqual(RequestHeader.from_dict(payload).thinking_level, "medium")

            payload.pop("thinking_level")
            self.assertIsNone(RequestHeader.from_dict(payload).thinking_level)
            payload["thinking_level"] = 1
            with self.assertRaises(ValueError):
                RequestHeader.from_dict(payload)

    def test_header_without_level_stays_none(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "s.jsonl", cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="好")]), session=store)
            asyncio.run(collect(runtime.run("问")))
            self.assertIsNone(headers(store)[-1].thinking_level)


class CliThinkingTest(unittest.TestCase):
    def test_print_and_run_options_carry_thinking(self) -> None:
        printed: list[PrintOptions] = []
        replayed: list[ReplOptions] = []

        async def fake_print(options: PrintOptions) -> int:
            printed.append(options)
            return 0

        async def fake_repl(options: ReplOptions) -> int:
            replayed.append(options)
            return 0

        with mock.patch("app.main.run_print", fake_print):
            self.assertEqual(main(["print", "你好", "--thinking", "high"]), 0)
        with mock.patch("app.main.run_repl", fake_repl):
            self.assertEqual(main(["run", "--thinking", "off", "--new"]), 0)

        self.assertEqual(len(printed), 1)
        self.assertEqual(printed[0].thinking, "high")
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0].thinking, "off")

    def test_thinking_defaults_to_none(self) -> None:
        printed: list[PrintOptions] = []

        async def fake_print(options: PrintOptions) -> int:
            printed.append(options)
            return 0

        with mock.patch("app.main.run_print", fake_print):
            self.assertEqual(main(["print", "你好"]), 0)
        self.assertIsNone(printed[0].thinking)

    def test_help_lists_thinking_levels_for_both_commands(self) -> None:
        for command in ("print", "run"):
            with self.subTest(command=command):
                with (
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    self.assertRaises(SystemExit) as caught,
                ):
                    build_parser().parse_args([command, "--help"])
                self.assertEqual(caught.exception.code, 0)
                text = out.getvalue()
                self.assertIn("--thinking", text)
                self.assertIn("{off,low,medium,high}", text)


if __name__ == "__main__":
    unittest.main()
