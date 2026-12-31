"""Runtime 转交循环新成员与投影消息源的测试."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.projection import AdapterDefaults, RequestHeader, SessionView
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import AssistantMessage, SystemMessage, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def build(
    stream: StreamFn,
    *,
    resolve: object = None,
    session: SessionStore | None = None,
    get_api_key: object = None,
    provider: str = "faux",
    model: str = "faux-1",
    temperature: float | None = None,
    max_tokens: int | None = None,
    context_window: int | None = None,
    cwd: str = ".",
) -> Runtime:
    return Runtime(
        stream=stream,
        provider=provider,
        model=model,
        system="你是测试助手.",
        cwd=cwd,
        session=session,
        context_window=context_window,
        get_api_key=get_api_key,  # type: ignore[arg-type]
        resolve_stream=resolve,  # type: ignore[arg-type]
        temperature=temperature,
        max_tokens=max_tokens,
    )


def headers(store: SessionStore) -> list[RequestHeader]:
    return [
        RequestHeader.from_dict(event.payload)
        for event in store.events()
        if event.type == "request/header"
    ]


class RuntimeProjectionTest(unittest.TestCase):
    def test_messages_are_folded_from_memory_event_stream(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = build(FauxStream([FauxStep(text="答")]), cwd=tmp)
            asyncio.run(collect(runtime.run("问")))
        messages = runtime.messages
        self.assertIsInstance(messages[0], SystemMessage)
        self.assertEqual([message.role for message in messages], ["system", "user", "assistant"])
        self.assertIsInstance(messages[-1], AssistantMessage)

    def test_messages_is_a_read_only_projection(self) -> None:
        runtime = build(FauxStream([]))
        self.assertIsNot(runtime.messages, runtime.messages)
        self.assertIsNone(type(runtime).messages.fset)

    def test_messages_match_session_projection_after_run_and_resume(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "s.jsonl", cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="答")]), session=store)
            asyncio.run(collect(runtime.run("问")))
            self.assertEqual(runtime.messages, SessionView.from_events(store.events()).messages)

            resumed = build(
                FauxStream([]),
                session=SessionStore(root / "s.jsonl", cwd=tmp),
            )
            self.assertEqual(resumed.messages, runtime.messages)
            self.assertIn("你是测试助手", resumed.prompt_text)
            self.assertIsInstance(resumed.messages[0], SystemMessage)
            self.assertIsInstance(resumed.messages[1], UserMessage)


class RuntimeEditTest(unittest.TestCase):
    def test_run_with_edit_entry_id_replaces_in_place_and_drops_tail(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "s.jsonl", cwd=tmp)
            runtime = build(
                FauxStream([FauxStep(text="旧回答"), FauxStep(text="新回答")]),
                session=store,
                cwd=tmp,
            )
            asyncio.run(collect(runtime.run("旧问题")))
            view = store.history()
            user_id = next(
                entry_id
                for entry_id, message in zip(view.message_ids, view.messages, strict=True)
                if isinstance(message, UserMessage) and entry_id is not None
            )
            self.assertEqual(runtime.last_user_entry_id, user_id)

            asyncio.run(collect(runtime.run("改过的问题", edit_entry_id=user_id)))
            self.assertEqual(runtime.last_user_entry_id, user_id)
            body = [
                message
                for message in runtime.messages
                if isinstance(message, (UserMessage, AssistantMessage))
            ]
            self.assertEqual(len(body), 2)
            self.assertIsInstance(body[0], UserMessage)
            self.assertIsInstance(body[1], AssistantMessage)
            self.assertEqual(cast(UserMessage, body[0]).content, "改过的问题")
            self.assertNotIn("旧回答", str(body))
            self.assertNotIn("旧问题", str(body))


class RuntimeRewindTest(unittest.TestCase):
    def test_rewind_drops_target_and_tail_and_next_run_keeps_remaining(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "s.jsonl", cwd=tmp)
            stream = FauxStream(
                [FauxStep(text="答一"), FauxStep(text="答二"), FauxStep(text="答三")]
            )
            runtime = build(stream, session=store, cwd=tmp)
            asyncio.run(collect(runtime.run("问一")))
            asyncio.run(collect(runtime.run("问二")))
            view = store.context()
            second = next(
                entry_id
                for entry_id, message in zip(view.message_ids, view.messages, strict=True)
                if isinstance(entry_id, str)
                and isinstance(message, UserMessage)
                and message.content == "问二"
            )
            self.assertEqual(runtime.last_user_entry_id, second)

            runtime.rewind_user_message(second)
            self.assertIsNone(runtime.last_user_entry_id)
            remaining = str(runtime.messages)
            self.assertIn("问一", remaining)
            self.assertNotIn("问二", remaining)
            self.assertNotIn("答二", str(runtime.history_messages()))

            asyncio.run(collect(runtime.run("问三")))
            request = str(stream.requests[-1].messages)
            self.assertIn("问一", request)
            self.assertIn("问三", request)
            self.assertNotIn("问二", request)
            self.assertNotIn("答二", request)

    def test_rewind_refreshes_project_context_hash(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "s.jsonl", cwd=tmp)
            stream = FauxStream(
                [FauxStep(text="答一"), FauxStep(text="答二"), FauxStep(text="答三")]
            )
            runtime = build(stream, session=store, cwd=tmp)
            asyncio.run(collect(runtime.run("问一")))
            (root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
            asyncio.run(collect(runtime.run("问二")))
            view = store.context()
            first = next(
                entry_id
                for entry_id, message in zip(view.message_ids, view.messages, strict=True)
                if isinstance(entry_id, str)
                and isinstance(message, UserMessage)
                and message.content == "问一"
            )

            runtime.rewind_user_message(first)
            remaining = str(runtime.messages)
            self.assertNotIn("先读再改", remaining)
            self.assertNotIn("问二", remaining)

            asyncio.run(collect(runtime.run("问三")))
            request = str(stream.requests[-1].messages)
            self.assertIn("先读再改", request)
            self.assertIn("问三", request)
            self.assertNotIn("问一", request)
            self.assertNotIn("问二", request)


class RuntimeSessionIdTest(unittest.TestCase):
    def test_session_id_becomes_available_after_first_run(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root / "s.jsonl", cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="答")]), session=store, cwd=tmp)
            self.assertIsNone(runtime.session_id)
            asyncio.run(collect(runtime.run("问")))
            header = store.header
            self.assertIsNotNone(header)
            assert header is not None
            self.assertEqual(runtime.session_id, header.id)


class RuntimeRequestHeaderTest(unittest.TestCase):
    def test_run_writes_header_reasons_initial_series_and_change(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            store = SessionStore(path, cwd=tmp)
            stream = FauxStream(
                [
                    FauxStep(text="一"),
                    FauxStep(text="二"),
                    FauxStep(text="三"),
                ]
            )
            runtime = build(stream, session=store)
            asyncio.run(collect(runtime.run("问一")))
            asyncio.run(collect(runtime.run("问二")))
            runtime.set_model("faux", "faux-2")
            asyncio.run(collect(runtime.run("问三")))

            found = headers(store)
            self.assertEqual(
                [header.reason for header in found],
                ["initial", "series", "change", "series"],
            )
            self.assertEqual(found[2].provider, "faux")
            self.assertEqual(found[2].model, "faux-2")

    def test_header_records_effective_values_and_adapter_defaults(self) -> None:
        with TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "s.jsonl", cwd=tmp)
            runtime = build(
                FauxStream([FauxStep(text="答")]),
                session=store,
                provider="deepseek",
                model="deepseek-chat",
                temperature=0.3,
                max_tokens=128,
                context_window=4096,
            )
            asyncio.run(collect(runtime.run("问")))

            header = headers(store)[-1]
            self.assertEqual(header.provider, "deepseek")
            self.assertEqual(header.model, "deepseek-chat")
            self.assertEqual(header.tools, ())
            self.assertEqual(header.temperature, 0.3)
            self.assertEqual(header.max_tokens, 128)
            self.assertEqual(header.context_window, 4096)
            self.assertEqual(
                header.adapter,
                AdapterDefaults(
                    protocol="openai",
                    context_window=128_000,
                    max_output=8_192,
                    tools=True,
                    vision=False,
                ),
            )

    def test_resumed_session_writes_resume_header(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            first = build(
                FauxStream([FauxStep(text="一")]),
                session=SessionStore(path, cwd=tmp),
            )
            asyncio.run(collect(first.run("问")))

            resumed = build(
                FauxStream([FauxStep(text="二")]),
                session=SessionStore(path, cwd=tmp),
            )
            asyncio.run(collect(resumed.run("再问")))

            self.assertEqual(headers(SessionStore(path, cwd=tmp))[-1].reason, "resume")

    def test_header_never_persists_api_key_or_env_values(self) -> None:
        secret = "sk-test-secret-value"

        def get_key(provider: str) -> str:
            del provider
            return secret

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            store = SessionStore(path, cwd=tmp)
            runtime = build(
                FauxStream([FauxStep(text="答")]),
                session=store,
                get_api_key=get_key,
            )
            asyncio.run(collect(runtime.run("问")))

            persisted = path.read_text(encoding="utf-8")
            self.assertNotIn(secret, persisted)
            payload = headers(store)[-1].to_dict()
            self.assertNotIn("api_key", payload)
            self.assertNotIn("key_env", payload)

    def test_failed_final_answer_logs_system_before_provider_call_without_credentials(self) -> None:
        first = FauxStream(
            [
                FauxStep(
                    tool_calls=(ToolCall(id="done", name="finish", arguments={}),),
                    stop_reason="toolUse",
                )
            ]
        )
        secret = "test-key-for-rewrite"
        snapshots: list[str] = []

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            if first.requests:
                snapshots.append(path.read_text(encoding="utf-8"))
                raise RuntimeError("收尾失败")
            return first(request)

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            runtime = Runtime(
                provider="faux",
                model="faux-1",
                cwd=tmp,
                stream=stream,
                session=SessionStore(path, cwd=tmp),
                get_api_key=lambda _: secret,
                final_prompt=lambda: "只输出正文",
            )
            asyncio.run(collect(runtime.run("问题")))
            self.assertIn("收尾失败", str(runtime.error_message))
            self.assertEqual(len(snapshots), 1)
            self.assertIn("只输出正文", snapshots[0].splitlines()[-1])
            self.assertNotIn(secret, path.read_text(encoding="utf-8"))
            self.assertNotIn("只输出正文", str(runtime.messages))

    def test_header_is_log_only_and_does_not_move_leaf(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            store = SessionStore(path, cwd=tmp)
            runtime = build(FauxStream([FauxStep(text="答")]), session=store)
            asyncio.run(collect(runtime.run("问")))

            header_events = [event for event in store.events() if event.type == "request/header"]
            self.assertEqual(len(header_events), 1)
            self.assertIsNone(store.get_entry(header_events[0].id))
            self.assertEqual(store.leaf, store.entries()[-1].id)
            self.assertIsInstance(SessionView.from_events(store.events()).header, RequestHeader)


class RuntimePassthroughTest(unittest.TestCase):
    def test_resolve_stream_switches_per_request(self) -> None:
        base = FauxStream([FauxStep(text="one")])
        alternate = FauxStream([FauxStep(text="two")])

        def resolve(provider: str, model: str) -> StreamFn | None:
            del provider
            return alternate if model == "faux-2" else None

        runtime = build(base, resolve=resolve)
        runtime.set_model("faux", "faux-2")
        asyncio.run(collect(runtime.run("换模型")))

        self.assertEqual(len(runtime.resolved_streams), 1)
        resolution = runtime.resolved_streams[0]
        self.assertEqual(resolution.provider, "faux")
        self.assertEqual(resolution.model, "faux-2")
        self.assertIs(resolution.stream, alternate)
        self.assertEqual(len(alternate.requests), 1)

    def test_wait_for_idle_returns_when_idle(self) -> None:
        runtime = build(FauxStream([FauxStep(text="ok")]))
        asyncio.run(runtime.wait_for_idle())
        self.assertFalse(runtime.is_streaming)

    def test_cancel_tool_call_is_forwarded(self) -> None:
        runtime = build(FauxStream([FauxStep(text="ok")]))
        asyncio.run(runtime.cancel_tool_call("missing"))

    def test_state_surface_is_forwarded(self) -> None:
        runtime = build(FauxStream([FauxStep(text="ok")]))
        self.assertFalse(runtime.is_streaming)
        self.assertIsNone(runtime.streaming_message)
        self.assertEqual(runtime.pending_tool_calls, frozenset())
        self.assertIsNone(runtime.error_message)


if __name__ == "__main__":
    unittest.main()
