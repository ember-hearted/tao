"""一个工作区只由一个常驻宿主消费派工队列。各客户端独立接收变更通知。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock, Timeout

from agent.entry import MessageEntry
from agent.lead import Delivery, LeadStore, TurnBusy, dispatch, reserve_turn
from agent.runtime import Runtime
from agent.session import SessionBackend, SessionStore
from ai.message import AssistantMessage, Message, RunIssue, TextContent, ToolResultMessage
from ai.providers import ProviderError

from .event_bus import event_bus_factory, watch_events
from .settings import load_settings

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LeadResult:
    text: str
    entry_id: str | None


class _RunFailure(ProviderError):
    def __init__(self, issue: RunIssue, tools: list[str]) -> None:
        super().__init__(issue.message, issue=issue)
        self.tools = tools


def _successful_batch(messages: list[Message]) -> list[str]:
    # 只看本次报错前紧邻的工具批。不能跨过用户输入或上一轮答复借用旧结果。
    names: list[str] = []
    for message in reversed(messages[:-1]):
        if not isinstance(message, ToolResultMessage):
            break
        if message.is_error:
            return []
        names.append(message.tool_name)
    return list(dict.fromkeys(reversed(names)))


def result_text(runtime: Runtime) -> LeadResult:
    if runtime.aborted:
        raise ValueError(runtime.error_message or "本次执行已终止")
    messages = runtime.messages
    if runtime.error_message:
        last = messages[-1] if messages else None
        if isinstance(last, AssistantMessage) and last.issue and last.stop_reason == "error":
            raise _RunFailure(last.issue, _successful_batch(messages))
        raise ValueError(runtime.error_message)
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            text = "".join(b.text for b in msg.content if isinstance(b, TextContent))
            entries = runtime.session.entries() if runtime.session else []
            entry_id = next(
                (
                    e.id
                    for e in reversed(entries)
                    if isinstance(e, MessageEntry) and e.message == msg
                ),
                None,
            )
            return LeadResult(text, entry_id)
    raise ValueError("执行会话没有返回结果")


class LeadService:
    def __init__(
        self,
        backend: SessionBackend,
        deliver: Callable[[Delivery], Awaitable[LeadResult | str]],
        *,
        busy: Callable[[Path], bool] = lambda _: False,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        self.backend = backend
        self.store = LeadStore(backend.directory, backend=backend)
        self._deliver = deliver
        self._busy = busy
        self.changed = changed
        self._revision = 0
        self._owner = FileLock(
            backend.directory / ".locks" / "dispatcher.lock", timeout=0, thread_local=False
        )
        self._active: dict[str, asyncio.Task[None]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._event_factory = event_bus_factory(load_settings())
        self._watcher: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._loop:
            return
        self._loop = asyncio.get_running_loop()
        self._watcher = self._loop.create_task(
            watch_events(self.store, self._event_factory, lambda: self._revision, self.notify),
            name="tao-workspace-events",
        )
        self.notify()

    async def stop(self) -> None:
        self._loop = None
        if self._timer:
            self._timer.cancel()
            self._timer = None
        tasks = list(self._active.values())
        if self._watcher:
            tasks.append(self._watcher)
            self._watcher = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._owner.release()

    def notify(self) -> None:
        loop = self._loop
        if loop and not loop.is_closed():
            loop.call_soon_threadsafe(self._soon, 0.03)

    def _soon(self, delay: float) -> None:
        loop = self._loop
        if not loop:
            return
        if self._timer:
            if self._timer.when() <= loop.time() + delay:
                return
            self._timer.cancel()
        self._timer = loop.call_later(delay, self._tick)

    def _tick(self) -> None:
        self._timer = None
        try:
            self._schedule()
        except Exception:
            _log.exception("领队调度失败")
            self._soon(3)

    def _schedule(self) -> None:
        if not self.store.database.exists():
            return
        state = self.store.snapshot(include_archived=True)
        rev = int(str(state["revision"]))
        if self._revision != rev:
            self._revision = rev
            self.changed()
        if not self._owner.is_locked:
            if not state["leader_id"]:
                return
            try:
                self._owner.acquire()
            except Timeout:
                self._soon(3)
                return
            self.store.recover()
            state = self.store.snapshot(include_archived=True)
        rows = state["tasks"]
        assert isinstance(rows, list)
        for row in rows:
            if isinstance(row, dict) and row["status"] in ("cancelled", "queued"):
                task = self._active.get(str(row["id"]))
                if task and not task.done() and not task.cancelling():
                    task.cancel()
        if not state["leader_path"]:
            return
        delay = self.store.mail_delay()
        if delay is not None:
            if delay > 0:
                self._soon(delay)
            else:
                self._launch("", Path(str(state["leader_path"])))
        if state["paused"]:
            return
        complete = {
            str(r["id"]) for r in rows if isinstance(r, dict) and r["status"] == "completed"
        }
        for row in rows:
            if not isinstance(row, dict) or row["status"] != "queued":
                continue
            deps = row["deps"]
            if not isinstance(deps, list) or not all(d in complete for d in deps):
                continue
            if len(self._active) - int("" in self._active) >= 3:
                return
            delay = float(str(row["due"])) - time.time()
            if delay > 0:
                self._soon(delay)
                continue
            path = row["session_path"]
            self._launch(str(row["id"]), Path(str(path)))

    def _launch(self, key: str, path: Path) -> None:
        if key in self._active:
            return
        if self._busy(path):
            self._soon(1)
            return
        task = asyncio.create_task(self._run(key, path), name="lead-" + key)
        self._active[key] = task

        def done(task: asyncio.Task[None]) -> None:
            self._active.pop(key, None)
            if not task.cancelled() and (error := task.exception()):
                _log.error("领队投递异常", exc_info=error)
                self._soon(2)
            else:
                self.notify()

        task.add_done_callback(done)

    async def _run(self, key: str, path: Path) -> None:
        try:
            with reserve_turn(path):
                item = self.store.claim(key, path)
                if item is None:
                    return
                try:
                    if (
                        path.is_symlink()
                        or path.resolve().parent != self.backend.directory
                        or self.backend.is_archived(path)
                    ):
                        raise ValueError("目标会话已不可用")
                    header = SessionStore(path, cwd="", backend=self.backend).header
                    if header and header.id != item.session_id:
                        raise ValueError("会话身份已变更")
                    if not header and (item.report or path.name != f"lead-{item.session_id}.jsonl"):
                        raise ValueError("找不到原会话")
                    token = dispatch.set(item)
                    try:
                        result = await self._deliver(item)
                    finally:
                        dispatch.reset(token)
                except asyncio.CancelledError:
                    self.store.finish(item, "执行中断, 请核对结果后重试", error=True)
                    raise
                except Exception as exc:
                    reason = str(exc) or type(exc).__name__
                    if isinstance(exc, _RunFailure):
                        if (
                            not item.report
                            and exc.issue.phase == "failed"
                            and exc.issue.code == "TRANSPORT"
                            and exc.tools
                        ):
                            tools = "、".join(exc.tools)[:200]
                            self.store.request_verification(
                                item,
                                f"{tools} 执行成功后, {reason}。请核对执行会话中的结果, "
                                "确认任务已完成或告知还需做什么。不要重复已完成的操作。",
                            )
                            return
                        limited = exc.issue.code == "RATE_LIMIT"
                    else:
                        limited = bool(re.search(r"\b429\b|\bTPM\b|rate.limit|限流", reason, re.I))
                    delay = 30 * item.attempt if limited and item.attempt < 3 else 0
                    issue = exc.issue if isinstance(exc, ProviderError) else None
                    self.store.finish(item, reason, error=True, cooldown=delay, issue=issue)
                else:
                    if isinstance(result, LeadResult):
                        self.store.finish(item, result.text, entry_id=result.entry_id)
                    else:
                        self.store.finish(item, result)
        except TurnBusy:
            self._soon(1)
            await asyncio.sleep(0.5)
