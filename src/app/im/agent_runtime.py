"""把平台无关 IM 会话接到 tao 的 AgentHost / GeneralAgent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections import deque
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Literal, Protocol, cast
from xml.sax.saxutils import escape, unescape

from agent.ask_user import Interaction
from agent.compaction import CompactionResult
from agent.entry import CustomEntry, MessageEntry
from agent.general import GeneralAgent
from agent.session import SessionBackend, SessionStore
from ai.event import (
    AgentEvent,
    MessageEnd,
    MessageReset,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
    TurnStart,
)
from ai.message import AssistantMessage, JsonValue, TextContent, ToolResultMessage
from ai.tool import ToolResult

from ..host import AgentHost
from .activity import ImActivityTracker
from .interaction import ImInteraction
from .model import ImActivity, ImDelivery, ImMessage, ImSessionRecord
from .sessions import DeliveryStart, ImAgentHost, ImSessionAgent

IM_DELIVERY_KIND = "im/delivery"
type ImRuntimeFactory = Callable[
    [ImSessionRecord, SessionStore, Interaction | None],
    GeneralAgent,
]
type ImOutputFactory = Callable[
    [ImSessionRecord, ImDelivery, ImMessage | None],
    ImTurnOutput | None,
]


class ImTurnOutput(Protocol):
    def update(self, activity: ImActivity) -> None: ...

    async def close(self, final: str | None = None) -> object: ...


def format_delivery(delivery: ImDelivery) -> str:
    chunks: list[str] = []
    if delivery.header:
        chunks.append(delivery.header)
    for message in delivery.messages:
        chunks.append(format_message(message))
    if not delivery.messages and delivery.content is not None:
        content = delivery.content
        chunks.append(
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        )
    return "\n\n".join(chunks) if chunks else "(空消息)"


def format_message(message: ImMessage) -> str:
    sender = message.sender.name or message.sender.id
    attrs = (
        f'seq="{message.seq}" from="{escape(sender, {chr(34): "&quot;"})}" time="{message.time}"'
    )
    if message.quote is not None:
        attrs += f' quote="{escape(message.quote.key)}"'
    return f"<im-message {attrs}>\n{escape(message.text)}\n</im-message>"


_CHAT_HEADER = re.compile(
    r'<im-chat key="[^"<>&\r\n]+" source="[^"<>&\r\n]+" type="(?:direct|group|topic|thread)" />'
)
_WRAPPED_MESSAGE = re.compile(
    r'\n\n<im-message seq="[0-9]+" from="(?:[^"<>&]|&(?:amp|lt|gt|quot);)+" time="[0-9]+"'
    r'(?: quote="(?:[^"<>&]|&(?:amp|lt|gt);)+")?>\n([^<>]*)\n</im-message>'
)


def delivery_text(text: str) -> str:
    """仅为历史显示还原完整的 dispatcher 投递。"""
    header = _CHAT_HEADER.match(text)
    if header is None:
        return text
    pos = header.end()
    bodies: list[str] = []
    while pos < len(text):
        message = _WRAPPED_MESSAGE.match(text, pos)
        if message is None:
            return text
        encoded = message[1]
        body = unescape(encoded)
        if escape(body) != encoded:
            return text
        bodies.append(body)
        pos = message.end()
    return "\n\n".join(bodies) if bodies else text


def _assistant_text(message: AssistantMessage) -> str:
    return "\n".join(block.text for block in message.content if isinstance(block, TextContent))


def _tool_result_text(result: ToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def _join_text(left: str, right: str) -> str:
    left = left.strip()
    right = right.strip()
    if left and right:
        return f"{left}\n\n{right}"
    return left or right


def _has_marker(store: SessionStore, message_id: str) -> bool:
    for entry in store.branch():
        if (
            isinstance(entry, CustomEntry)
            and entry.custom_kind == IM_DELIVERY_KIND
            and isinstance(entry.data, dict)
        ):
            data = cast(dict[str, object], entry.data)
            if data.get("message_id") == message_id:
                return True
    return False


def session_has_delivery(
    path: Path,
    *,
    cwd: str,
    backend: SessionBackend,
    message_id: str,
) -> bool:
    if not backend.exists(path):
        return False
    return _has_marker(SessionStore(path, cwd=cwd, backend=backend), message_id)


def _legacy_task_id(message: ToolResultMessage) -> str | None:
    if message.tool_name != "schedule_create" or message.is_error:
        return None
    if isinstance(message.details, dict) and "id" in message.details:
        return None
    # 旧版工具只在结果正文里返回任务 id。
    if not message.content or not isinstance(message.content[0], TextContent):
        return None
    try:
        result: JsonValue = json.loads(message.content[0].text)
    except json.JSONDecodeError:
        return None
    task = result.get("task") if isinstance(result, dict) else None
    task_id = task.get("id") if isinstance(task, dict) else None
    return task_id if isinstance(task_id, str) else None


def schedule_origin(store: SessionStore, task_id: str) -> ImMessage | str | None:
    """取创建者的触发消息。旧版只能从工具结果回溯到该轮的投递标识。"""
    message_id: JsonValue = None
    for entry in store.branch():
        if isinstance(entry, CustomEntry) and isinstance(entry.data, dict):
            if entry.custom_kind == IM_DELIVERY_KIND:
                message_id = entry.data.get("message_id")
            elif entry.custom_kind == "im/schedule" and entry.data.get("id") == task_id:
                return ImMessage.from_payload(entry.data.get("trigger"))
        elif (
            isinstance(message_id, str)
            and isinstance(entry, MessageEntry)
            and isinstance(entry.message, ToolResultMessage)
            and _legacy_task_id(entry.message) == task_id
        ):
            return message_id
    return None


def _record_delivery(
    path: Path,
    *,
    cwd: str,
    backend: SessionBackend,
    message_id: str,
) -> None:
    store = SessionStore(path, cwd=cwd, backend=backend)
    if _has_marker(store, message_id):
        return
    store.append_custom(IM_DELIVERY_KIND, {"message_id": message_id})


def _record_schedule(store: SessionStore, result: ToolResult, trigger: ImMessage) -> None:
    if result.is_error or not isinstance(result.details, dict):
        return
    # 定时任务可能晚于 IM 收据过期。只保留原发起人的路由和鉴权信息。
    origin = ImMessage(
        key=trigger.key,
        chat=trigger.chat,
        sender=trigger.sender,
        seq=trigger.seq,
        text="",
        time=trigger.time,
        via=trigger.via,
    )
    store.append_custom(
        "im/schedule", {"id": result.details.get("id"), "trigger": origin.to_payload()}
    )


class TaoImAgent:
    def __init__(
        self,
        record: ImSessionRecord,
        session_path: Path,
        *,
        backend: SessionBackend,
        runtime_factory: ImRuntimeFactory,
        interaction: ImInteraction | None = None,
        output_factory: ImOutputFactory | None = None,
        activity: ImActivityTracker | None = None,
    ) -> None:
        self.record = record
        self.session_path = session_path
        self._backend = backend
        self._runtime_factory = runtime_factory
        self._interaction = interaction
        self._output_factory = output_factory
        self._activity = activity
        self._queue: deque[tuple[str, ImDelivery, DeliveryStart | None]] = deque()
        self._queued: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._runtime: GeneralAgent | None = None
        self._abort_tasks: set[asyncio.Task[None]] = set()
        self._running = False
        self._closed = False
        self._turn = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def running(self) -> bool:
        return self._running

    def cancel(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        task = asyncio.create_task(runtime.abort())
        self._abort_tasks.add(task)
        task.add_done_callback(self._abort_tasks.discard)

    async def accept(self, message_id: str, delivery: ImDelivery) -> None:
        await self.enqueue(message_id, delivery, None)

    async def enqueue(
        self, message_id: str, delivery: ImDelivery, on_start: DeliveryStart | None
    ) -> None:
        if self._closed:
            raise RuntimeError("IM session agent is closed")
        if message_id in self._queued:
            return
        self._queued.add(message_id)
        self._queue.append((message_id, delivery, on_start))
        if not self._running:
            self._running = True
            self._idle.clear()
            self._task = asyncio.create_task(
                self._worker(),
                name=f"tao-im-agent-{self.record.session_id}",
            )

    async def when_idle(self) -> None:
        await self._idle.wait()

    async def compact(self) -> CompactionResult:
        if self._running:
            return CompactionResult("busy")
        if not self._backend.exists(self.session_path):
            return CompactionResult("empty")
        session = SessionStore(
            self.session_path,
            cwd=self.record.composition.cwd,
            backend=self._backend,
        )
        runtime = self._runtime_factory(self.record, session, self._interaction)
        try:
            return await runtime.compact_context()
        finally:
            await runtime.close()

    async def close(self) -> None:
        self._closed = True
        self.cancel()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._abort_tasks:
            await asyncio.gather(*self._abort_tasks, return_exceptions=True)
        self._queue.clear()
        self._queued.clear()
        self._running = False
        self._idle.set()

    async def _worker(self) -> None:
        try:
            while self._queue and not self._closed:
                message_id, delivery, on_start = self._queue.popleft()
                try:
                    # 仅在出队时确认。已开始的轮次可能产生外部副作用, 重启后不自动重放。
                    write_marker = partial(
                        _record_delivery,
                        self.session_path,
                        cwd=self.record.composition.cwd,
                        backend=self._backend,
                        message_id=message_id,
                    )
                    if on_start is None:
                        write_marker()
                    else:
                        await on_start(write_marker)
                    await self._run_delivery(delivery)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logging.getLogger(__name__).exception(
                        "IM session %s turn failed",
                        self.record.session_id,
                    )
                finally:
                    self._queued.discard(message_id)
        finally:
            self._running = False
            self._task = None
            self._idle.set()

    async def _run_delivery(self, delivery: ImDelivery) -> None:
        session = SessionStore(
            self.session_path,
            cwd=self.record.composition.cwd,
            backend=self._backend,
        )
        trigger = delivery.trigger
        if trigger is None and delivery.messages:
            trigger = delivery.messages[-1]
        output = (
            None
            if self._output_factory is None
            else self._output_factory(self.record, delivery, trigger)
        )
        token = (
            self._interaction.bind(trigger.chat.key, trigger.key, user_id=trigger.sender.id)
            if self._interaction is not None and trigger is not None
            else None
        )
        runtime: GeneralAgent | None = None
        done_text = ""
        current_text = ""
        self._turn += 1
        current_turn = self._turn
        error_text: str | None = None
        try:
            runtime = self._runtime_factory(self.record, session, self._interaction)
            self._runtime = runtime
            prompt = format_delivery(delivery)
            async for event in runtime.run(prompt, trusted_input=False):
                if (
                    isinstance(event, ToolExecutionEnd)
                    and event.tool_name == "schedule_create"
                    and trigger is not None
                ):
                    _record_schedule(session, event.result, trigger)
                done_text, current_text, current_turn = self._handle_event(
                    event,
                    done_text,
                    current_text,
                    current_turn,
                    output,
                )
        except asyncio.CancelledError:
            error_text = "已中止"
        except Exception as error:
            error_text = str(error)
            logging.getLogger(__name__).exception(
                "IM session %s run failed",
                self.record.session_id,
            )
        finally:
            if self._interaction is not None and token is not None:
                self._interaction.reset(token)
            if runtime is not None:
                with contextlib.suppress(Exception):
                    await runtime.close()
            self._runtime = None
        final_text = done_text.strip() or current_text.strip()
        if error_text is None and runtime is not None:
            error_text = runtime.error_message
        if self._activity is not None:
            session_id = self.record.session_id
            if self._activity.running(session_id):
                if error_text is not None:
                    aborted = error_text == "已中止"
                    status: Literal["aborted", "error"] = "aborted" if aborted else "error"
                    self._activity.settle(
                        session_id,
                        current_turn or 1,
                        status,
                        error=None if aborted else error_text,
                    )
                else:
                    self._activity.idle(session_id)
            elif error_text is not None and error_text != "已中止":
                current = self._activity.current(session_id)
                if current is not None and current.error is None:
                    self._activity.fail(session_id, current_turn or 1, error_text)
            self._publish_activity(output)
        if error_text is not None:
            if error_text == "已中止":
                final_text = final_text or "已停止。"
            elif final_text:
                final_text = f"{final_text}\n\n处理失败: {error_text}"
            else:
                final_text = f"处理失败: {error_text}"
        final_text = final_text or "(无文本回复)"
        if output is not None:
            try:
                await output.close(final_text)
            except Exception:
                logging.getLogger(__name__).exception(
                    "IM session %s output failed",
                    self.record.session_id,
                )

    def _publish_activity(self, output: ImTurnOutput | None) -> None:
        if output is None or self._activity is None:
            return
        current = self._activity.current(self.record.session_id)
        if current is not None and current.turn == self._turn:
            output.update(current)

    def _handle_event(
        self,
        event: AgentEvent,
        done_text: str,
        current_text: str,
        current_turn: int,
        output: ImTurnOutput | None,
    ) -> tuple[str, str, int]:
        session_id = self.record.session_id
        activity = self._activity
        if isinstance(event, TurnStart):
            if current_turn == 0:
                current_turn = event.turn
            if activity is not None:
                activity.turn_started(session_id, current_turn)
                self._publish_activity(output)
        elif isinstance(event, MessageStart):
            if isinstance(event.message, AssistantMessage):
                current_text = ""
        elif isinstance(event, MessageUpdate):
            if event.delta:
                current_text += event.delta
                if activity is not None:
                    activity.text_delta(session_id, event.delta)
                    self._publish_activity(output)
            if event.thinking_delta and activity is not None:
                activity.reasoning_delta(session_id, event.thinking_delta)
                self._publish_activity(output)
        elif isinstance(event, MessageReset):
            current_text = ""
            self._publish_activity(output)
        elif isinstance(event, ToolExecutionStart):
            if activity is not None:
                activity.tool_call(
                    session_id,
                    current_turn or 1,
                    event.tool_call_id,
                    event.tool_name,
                    json.dumps(event.args, ensure_ascii=False, separators=(",", ":")),
                )
                self._publish_activity(output)
        elif isinstance(event, ToolExecutionEnd):
            if activity is not None:
                activity.tool_result(
                    session_id,
                    current_turn or 1,
                    event.tool_call_id,
                    _tool_result_text(event.result),
                    is_error=event.result.is_error,
                )
                self._publish_activity(output)
        elif isinstance(event, MessageEnd):
            if isinstance(event.message, AssistantMessage):
                text = _assistant_text(event.message)
                if text.strip():
                    done_text = _join_text(done_text, text)
                    if activity is not None and not current_text:
                        activity.text_delta(session_id, text)
                current_text = ""
                self._publish_activity(output)
        elif isinstance(event, TurnEnd) and activity is not None:
            reason = event.message.stop_reason
            status: Literal["completed", "aborted", "error"] = (
                "aborted" if reason == "aborted" else "error" if reason == "error" else "completed"
            )
            if status != "completed" or not event.tool_results:
                activity.settle(
                    session_id,
                    current_turn or 1,
                    status,
                    error=event.message.error_message if status == "error" else None,
                )
            self._publish_activity(output)
        return done_text, current_text, current_turn


class TaoImAgentHost(ImAgentHost):
    def __init__(
        self,
        agent_host: AgentHost,
        *,
        runtime_factory: ImRuntimeFactory,
        interaction: ImInteraction | None = None,
        output_factory: ImOutputFactory | None = None,
    ) -> None:
        self._agent_host = agent_host
        self._runtime_factory = runtime_factory
        self._interaction = interaction
        self._output_factory = output_factory
        self._agents: dict[str, TaoImAgent] = {}
        self._activity: ImActivityTracker | None = None

    def bind_activity(self, activity: ImActivityTracker) -> None:
        self._activity = activity

    def _path(self, session_id: str) -> Path:
        return self._agent_host.session_backend.directory / f"{session_id}.jsonl"

    @property
    def _backend(self) -> SessionBackend:
        return self._agent_host.session_backend

    @property
    def _default_cwd(self) -> str:
        return self._agent_host.cwd

    def live(self, session_id: str) -> ImSessionAgent | None:
        return self._agents.get(session_id)

    async def open(self, record: ImSessionRecord) -> ImSessionAgent:
        existing = self._agents.get(record.session_id)
        if (
            existing is not None
            and existing.record.composition == record.composition
            and existing.record.output == record.output
        ):
            return existing
        if existing is not None:
            await existing.close()
        agent = TaoImAgent(
            record,
            self._path(record.session_id),
            backend=self._backend,
            runtime_factory=self._runtime_factory,
            interaction=self._interaction,
            output_factory=self._output_factory,
            activity=self._activity,
        )
        self._agents[record.session_id] = agent
        return agent

    async def dispose(self, session_id: str) -> None:
        agent = self._agents.pop(session_id, None)
        if agent is not None:
            await agent.close()

    async def dispose_all(self) -> None:
        agents = list(self._agents.values())
        self._agents.clear()
        await asyncio.gather(
            *(agent.close() for agent in agents),
            return_exceptions=True,
        )

    async def exists(self, session_id: str) -> bool:
        return self._backend.exists(self._path(session_id))

    async def has_message(self, session_id: str, message_id: str) -> bool:
        agent = self._agents.get(session_id)
        cwd = agent.record.composition.cwd if agent is not None else self._default_cwd
        return session_has_delivery(
            self._path(session_id),
            cwd=cwd,
            backend=self._backend,
            message_id=message_id,
        )


__all__ = (
    "IM_DELIVERY_KIND",
    "ImOutputFactory",
    "ImRuntimeFactory",
    "ImTurnOutput",
    "TaoImAgent",
    "TaoImAgentHost",
    "delivery_text",
    "format_delivery",
    "format_message",
    "schedule_origin",
    "session_has_delivery",
)
