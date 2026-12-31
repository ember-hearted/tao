"""定时任务的持久存储, 规则推进与后台投递循环.

服务不创建会话也不驱动模型: 调用方给一个异步投递回调, 回调拿到到期的任务,
把提醒送进会话并返回实际使用的会话路径 (新建目标时由宿主分配). 投递成功或前置检查跳过后
服务推进 scheduled_at 并落盘; 投递失败保留任务, 由下一轮循环重试.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import threading
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import EllipsisType
from typing import Literal, cast

from filelock import FileLock, Timeout

from ai.message import JsonValue

from .model import (
    HISTORY_LIMIT,
    ScheduledTask,
    ScheduleError,
    SchedulePrecheck,
    ScheduleTarget,
    ScheduleTiming,
    TaskStatus,
    format_instant,
    utc_now,
    validate_title,
)

# 投递回调: 把任务提醒送进某个会话, 返回该会话文件路径 (投递进已有会话时
# 返回原路径; 新建目标由宿主分配新路径). 返回 None 表示不需要记录路径.
type Deliver = Callable[[ScheduledTask], Awaitable[str | None]]


class SkipDelivery(Exception):
    """当前宿主不接管此目标, 留给另一个入口。"""


def _utc(value: datetime) -> datetime:
    """把注入的时钟结果规范成带 UTC 时区的时刻."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ScheduleService:
    """一条定时任务库. 单文件 JSON 存储, 写入前持进程锁重读, 落盘用原子替换."""

    def __init__(
        self,
        path: str | Path,
        *,
        now: Callable[[], datetime] | None = None,
        poll_interval: float = 1.0,
        run_precheck: Callable[[ScheduledTask], Awaitable[str | None]] | None = None,
        default_tool_target: Literal["new_once", "session"] = "new_once",
    ) -> None:
        self.path = Path(path)
        self.default_tool_target = default_tool_target
        self.run_precheck = run_precheck
        self._now = now or utc_now
        self._poll_interval = max(0.01, poll_interval)
        self._lock = threading.RLock()
        self._tasks: dict[str, ScheduledTask] = {}
        self.last_error: str | None = None
        self._load()

    @contextmanager
    def _write(self) -> Generator[None]:
        with self._lock, FileLock(str(self.path) + ".lock", timeout=15):
            self._load()
            yield

    def _load(self) -> None:
        try:
            raw: object = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._tasks = {}
            return
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ScheduleError("invalid_store", f"读不了任务库 {self.path}: {error}") from error
        if not isinstance(raw, dict):
            raise ScheduleError("invalid_store", "任务库顶层必须是对象")
        raw_tasks = cast(Mapping[str, object], raw).get("tasks", [])
        if not isinstance(raw_tasks, list):
            raise ScheduleError("invalid_store", "任务库的 tasks 必须是列表")
        tasks: dict[str, ScheduledTask] = {}
        for item in cast(list[JsonValue], raw_tasks):
            task = ScheduledTask.from_payload(item)
            if task.id in tasks:
                raise ScheduleError("invalid_store", f"任务 id 重复: {task.id}")
            tasks[task.id] = task
        self._tasks = tasks

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, JsonValue] = {
            "version": 1,
            "tasks": [task.to_payload() for _, task in sorted(self._tasks.items())],
        }
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    def get(self, task_id: str) -> ScheduledTask:
        with self._lock:
            self._load()
            return self._get(task_id)

    def _get(self, task_id: str) -> ScheduledTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise ScheduleError("not_found", f"没有这个定时任务: {task_id}")
        return task

    def list(self, active: bool | None = None) -> list[ScheduledTask]:
        with self._lock:
            self._load()
            tasks = list(self._tasks.values())
        if active is not None:
            tasks = [task for task in tasks if (task.status == "active") == active]
        return sorted(
            tasks,
            key=lambda task: (0 if task.status == "active" else 1, task.scheduled_at, task.id),
        )

    def due(self, now: datetime | None = None) -> list[ScheduledTask]:
        current = _utc(self._now() if now is None else now)
        return [task for task in self.list(active=True) if task.scheduled_dt <= current]

    def _new_id(self) -> str:
        for _ in range(100):
            candidate = f"sch-{secrets.token_hex(4)}"
            if candidate not in self._tasks:
                return candidate
        raise ScheduleError("invalid_state", "无法生成唯一的任务 id")

    def create(
        self,
        *,
        title: str,
        prompt: str,
        timing: ScheduleTiming | JsonValue,
        target: ScheduleTarget | JsonValue = None,
        paused: JsonValue = False,
        precheck: JsonValue = None,
    ) -> ScheduledTask:
        current = _utc(self._now())
        parsed_timing = (
            timing if isinstance(timing, ScheduleTiming) else ScheduleTiming.from_payload(timing)
        )
        parsed_target = (
            target if isinstance(target, ScheduleTarget) else ScheduleTarget.from_payload(target)
        )
        if not isinstance(paused, bool):
            raise ScheduleError("invalid_input", "paused 必须是布尔值")
        check = SchedulePrecheck.from_payload(precheck)
        clean_title = validate_title(title)
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ScheduleError("invalid_input", "prompt 不能为空")
        first = parsed_timing.first_occurrence(current)
        stamp = format_instant(current)
        with self._write():
            task = ScheduledTask(
                id=self._new_id(),
                title=clean_title,
                prompt=clean_prompt,
                timing=parsed_timing,
                scheduled_at=format_instant(first),
                target=parsed_target,
                status="paused" if paused else "active",
                precheck=check,
                created_at=stamp,
                updated_at=stamp,
            )
            self._tasks[task.id] = task
            self._save()
            return task

    def update(
        self,
        task_id: str,
        *,
        title: str | None = None,
        prompt: str | None = None,
        timing: ScheduleTiming | JsonValue | None = None,
        target: ScheduleTarget | JsonValue | None = None,
        precheck: JsonValue | EllipsisType = ...,
    ) -> ScheduledTask:
        current = _utc(self._now())
        stamp = format_instant(current)
        with self._write():
            task = self._get(task_id)
            clean_title = task.title if title is None else validate_title(title)
            clean_prompt = task.prompt if prompt is None else prompt.strip()
            if not clean_prompt:
                raise ScheduleError("invalid_input", "prompt 不能为空")
            new_timing = task.timing
            scheduled_at = task.scheduled_at
            if timing is not None:
                new_timing = (
                    timing
                    if isinstance(timing, ScheduleTiming)
                    else ScheduleTiming.from_payload(timing)
                )
                scheduled_at = format_instant(new_timing.first_occurrence(current))
            new_target = task.target
            if target is not None:
                new_target = (
                    target
                    if isinstance(target, ScheduleTarget)
                    else ScheduleTarget.from_payload(target)
                )
            updated = replace(
                task,
                title=clean_title,
                prompt=clean_prompt,
                timing=new_timing,
                scheduled_at=scheduled_at,
                target=new_target,
                precheck=task.precheck
                if precheck is ...
                else SchedulePrecheck.from_payload(precheck),
                updated_at=stamp,
            )
            self._tasks[task_id] = updated
            self._save()
            return updated

    def pause(self, task_id: str) -> ScheduledTask:
        stamp = format_instant(_utc(self._now()))
        with self._write():
            task = self._get(task_id)
            if task.status == "ended":
                raise ScheduleError("invalid_state", "已结束的任务不能暂停")
            updated = replace(
                task,
                status="paused",
                updated_at=stamp,
            )
            self._tasks[task_id] = updated
            self._save()
            return updated

    def resume(self, task_id: str) -> ScheduledTask:
        current = _utc(self._now())
        stamp = format_instant(current)
        with self._write():
            task = self._get(task_id)
            if task.status == "active":
                return task
            scheduled_at = task.scheduled_dt
            if scheduled_at <= current:
                if task.timing.kind in ("after", "at"):
                    raise ScheduleError("invalid_state", "一次性任务已过期, 请先用 update 换新时间")
                scheduled_at = task.timing.first_occurrence(current)
            updated = replace(
                task,
                scheduled_at=format_instant(scheduled_at),
                status="active",
                updated_at=stamp,
            )
            self._tasks[task_id] = updated
            self._save()
            return updated

    def delete(self, task_id: str) -> ScheduledTask:
        with self._write():
            task = self._get(task_id)
            del self._tasks[task_id]
            self._save()
            return task

    def complete_delivery(
        self,
        task_id: str,
        *,
        occurrence: str,
        session_path: str | None = None,
    ) -> ScheduledTask:
        return self._record(task_id, occurrence, "delivered", session_path=session_path)

    def _record(
        self,
        task_id: str,
        occurrence: str,
        result: Literal["delivered", "skipped_precheck", "failed"],
        *,
        session_path: str | None = None,
        reason: str | None = None,
        expected: ScheduledTask | None = None,
    ) -> ScheduledTask:
        current = _utc(self._now())
        stamp = format_instant(current)
        with self._write():
            task = self._get(task_id)
            if task.status != "active" or task.scheduled_at != occurrence:
                return task
            if expected is not None and task != expected:
                return task
            occurred, next_dt = task.timing.next_after_due(task.scheduled_dt, current)
            record: dict[str, JsonValue] = {
                "scheduled_at": format_instant(occurred),
                "recorded_at": stamp,
                "status": result,
            }
            if reason is not None:
                record["reason"] = reason
            target = task.target
            receipt = task.last_delivery
            status: TaskStatus = "active" if next_dt is not None else "ended"
            if result == "failed":
                if (
                    task.history
                    and task.history[-1].get("status") == "failed"
                    and task.history[-1].get("reason") == reason
                    and task.history[-1].get("scheduled_at") == record["scheduled_at"]
                ):
                    return task
                next_dt = task.scheduled_dt
                status = "active"
            elif result == "delivered":
                receipt = {"scheduled_at": record["scheduled_at"], "delivered_at": stamp}
                if session_path:
                    receipt["session_path"] = session_path
                    if target.kind == "new_once":
                        target = ScheduleTarget(
                            kind="session", session_path=session_path, cwd=target.cwd
                        )
            updated = replace(
                task,
                scheduled_at=format_instant(next_dt or occurred),
                target=target,
                status=status,
                updated_at=stamp,
                last_delivery=receipt,
                history=(*task.history[1 - HISTORY_LIMIT :], record),
            )
            self._tasks[task_id] = updated
            self._save()
            return updated

    async def _check(self, task: ScheduledTask) -> str | None:
        if self.run_precheck is None:
            return "宿主没有配置前置检查"
        assert task.precheck is not None
        try:
            async with asyncio.timeout(task.precheck.timeout_seconds):
                return await self.run_precheck(task)
        except SkipDelivery:
            raise
        except TimeoutError:
            return f"前置检查超时 ({task.precheck.timeout_seconds} 秒)"
        except Exception as error:
            return f"前置检查出错 ({type(error).__name__})"

    def _delay_until_due(self) -> float:
        current = _utc(self._now())
        with self._lock:
            pending = [
                task.scheduled_dt
                for task in self._tasks.values()
                if task.status == "active" and task.scheduled_dt > current
            ]
        if not pending:
            return self._poll_interval
        return max(0.0, min((min(pending) - current).total_seconds(), self._poll_interval))

    async def process_due(self, deliver: Deliver) -> bool:
        """每轮最多成功投递一条。宿主跳过或投递失败的任务不阻塞其他任务。"""
        for task in self.due():
            # 模型在投递期间可能编辑任务库, 因此只锁本任务。
            key = hashlib.sha256(task.id.encode()).hexdigest()
            lock = FileLock(self.path.parent / ".locks" / f"schedule-{key}.lock", timeout=0)
            try:
                lock.acquire()
            except Timeout:
                continue
            try:
                if self.get(task.id) != task:
                    continue
                if task.precheck is not None:
                    reason = await self._check(task)
                    if self.get(task.id) != task:
                        continue
                    if reason is not None:
                        self._record(
                            task.id,
                            task.scheduled_at,
                            "skipped_precheck",
                            reason=reason,
                            expected=task,
                        )
                        self.last_error = None
                        return True
                try:
                    session_path = await deliver(task)
                except SkipDelivery:
                    raise
                except Exception as error:
                    self._record(
                        task.id,
                        task.scheduled_at,
                        "failed",
                        reason=type(error).__name__,
                        expected=task,
                    )
                    raise
                self.complete_delivery(
                    task.id, occurrence=task.scheduled_at, session_path=session_path
                )
                self.last_error = None
                return True
            except SkipDelivery:
                continue
            except Exception as error:
                self.last_error = f"{type(error).__name__}: {error}"
            finally:
                lock.release()
        return False

    async def run_forever(self, deliver: Deliver) -> None:
        """后台循环: 到期就投递; 投递失败时按轮询间隔重试, 不忙等."""
        while True:
            try:
                if await self.process_due(deliver):
                    continue
            except (OSError, ScheduleError) as error:
                self.last_error = f"{type(error).__name__}: {error}"
            delay = self._poll_interval if self.last_error is not None else self._delay_until_due()
            await asyncio.sleep(max(0.01, delay))


__all__ = ("Deliver", "ScheduleService", "SkipDelivery")
