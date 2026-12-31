"""一个 GeneralAgent 独占的作业表. 前台等待结束只交还控制权, 不重启任务."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, cast
from uuid import uuid4

from ai.message import JsonValue, Message, TextContent, UserMessage
from ai.tool import (
    AbortHandle,
    ConstrainedSampling,
    ExecutionDeadline,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)


def seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not 0 < value <= 2_147_483:
        raise ValueError("时间必须为有限正数(秒)")
    return float(value)


@dataclass(frozen=True, slots=True, kw_only=True)
class JobPolicy:
    yield_timeout: float = 10
    auto_background: bool = True
    max_background_jobs: int = 8
    default_timeout: float = 300
    timeouts: Mapping[str, float] = field(default_factory=dict[str, float])

    def __post_init__(self) -> None:
        seconds(self.yield_timeout)
        seconds(self.default_timeout)
        for value in self.timeouts.values():
            seconds(value)
        if type(self.max_background_jobs) is not int or self.max_background_jobs < 1:
            raise ValueError("max_background_jobs 必须为正整数")
        if type(self.auto_background) is not bool:
            raise ValueError("auto_background 必须为布尔值")


type Status = Literal["running", "completed", "failed", "cancelled", "timed_out"]


@dataclass(slots=True)
class _Job:
    id: str
    name: str
    task: asyncio.Task[ToolResult]
    notify: bool = False
    partial: ToolResult | None = None
    progress: ToolUpdate | None = None
    promoted: bool = False

    def update(self, result: ToolResult) -> None:
        self.partial = result
        if self.progress is not None:
            self.progress(result)

    @property
    def status(self) -> Status:
        if not self.task.done():
            return "running"
        if self.task.cancelled():
            return "cancelled"
        result = self.task.result()
        if isinstance(result.details, dict) and result.details.get("code") == "TOOL_TIMEOUT":
            return "timed_out"
        return "failed" if result.is_error else "completed"

    def snapshot(self) -> ToolResult:
        status = self.status
        data: dict[str, JsonValue] = {"job_id": self.id, "status": status, "tool": self.name}
        if status == "running":
            result = self.partial or make_result("")
        elif status == "cancelled":
            result = make_result("任务已取消", is_error=True)
        else:
            self.notify = False
            result = self.task.result()
        header = f"[job_id={self.id} status={status}]"
        if status == "running":
            if self.promoted:
                header += (
                    " Command passed its time limit and is still running."
                    " Use job_output to read it; do not start it again."
                )
            else:
                header += (
                    " Running in the background. Use job_output to read it; do not start it again."
                )
        payload = result.structured_content
        if isinstance(payload, dict):
            data = {**payload, **data}
        return replace(
            result,
            content=[TextContent(text=header + "\n"), *result.content],
            structured_content=data,
        )


class JobManager:
    def __init__(self, policy: JobPolicy = JobPolicy(), *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.policy = policy
        self._jobs: dict[str, _Job] = {}
        self._closed = False

    @property
    def running(self) -> bool:
        return any(not job.task.done() for job in self._jobs.values())

    def notifications(self) -> list[Message]:
        messages: list[Message] = []
        for job in self._jobs.values():
            if job.notify and job.task.done():
                job.notify = False
                messages.append(
                    UserMessage(
                        content=(
                            f"[Background task {job.id} {job.status}] "
                            "Use job_output to read the result."
                        ),
                        timestamp=int(time.time() * 1000),
                    )
                )
        return messages

    async def execute(
        self, tool: Tool, call_id: str, params: dict[str, JsonValue], context: ToolContext
    ) -> ToolResult:
        if self._closed or context.signal.aborted:
            raise RuntimeError("任务已中止")
        can_detach = getattr(tool, "supports_background", False) is True
        background = params.get("run_in_background", False) if can_detach else False
        if not isinstance(background, bool):
            raise ValueError("run_in_background 必须为布尔值")
        if background and not self.enabled:
            raise ValueError("此 Agent 已禁用后台任务")
        args = dict(params)
        if can_detach:
            args.pop("run_in_background", None)

        async def invoke(ctx: ToolContext) -> ToolResult:
            if getattr(tool, "manages_timeout", False):
                return await tool.execute(call_id, args, ctx, ctx.on_update)
            group = getattr(tool, "timeout_group", tool.name)
            timeout = self.policy.timeouts.get(
                tool.name,
                self.policy.timeouts.get(
                    group, getattr(tool, "timeout_seconds", self.policy.default_timeout)
                ),
            )
            deadline = asyncio.timeout(seconds(timeout))
            try:
                async with deadline:
                    return await tool.execute(call_id, args, ctx, ctx.on_update)
            except TimeoutError as error:
                hint = getattr(tool, "timeout_hint", None)
                if hint and deadline.expired():
                    raise TimeoutError(f"{tool.name} 执行超时 ({timeout:g} 秒)。{hint}") from error
                raise

        if not can_detach or not self.enabled:
            return await invoke(context)
        limits = getattr(tool, "timeouts", None)
        soft: float | None = None
        hard: float | None = None
        if getattr(tool, "manages_timeout", False) is True and callable(limits):
            limits_fn = cast("Callable[[dict[str, JsonValue]], tuple[float, float]]", limits)
            soft, hard = limits_fn(args)
        wait_budget: float | None
        if soft is None:
            if not (background or self.policy.auto_background):
                return await invoke(context)
            wait_budget = None if background else self.policy.yield_timeout
        elif background:
            wait_budget = None
        elif self.policy.auto_background:
            wait_budget = min(self.policy.yield_timeout, soft)
        else:
            wait_budget = soft
        if sum(not j.task.done() for j in self._jobs.values()) >= self.policy.max_background_jobs:
            raise RuntimeError("已达到并发任务上限, 请先用 job_list 查看任务")
        # 先保留槽位再启动, 防止超出容量后留下无法管理的进程.
        for key, old in list(self._jobs.items()):
            if len(self._jobs) < 64:
                break
            if old.task.done():
                del self._jobs[key]
        job_id = uuid4().hex

        async def run() -> ToolResult:
            try:
                ctx = replace(context, on_update=job.update)
                if hard is not None:
                    ctx = replace(ctx, deadline=ExecutionDeadline(seconds=hard))
                return await invoke(ctx)
            except TimeoutError as error:
                return make_result(
                    str(error) or "工具执行超时", is_error=True, details={"code": "TOOL_TIMEOUT"}
                )
            except Exception as error:
                return make_result(str(error), is_error=True)
            finally:
                # 终态只读取任务结果, 不再保留上一份输出预览。
                job.partial = None

        task = asyncio.create_task(run(), name=f"job-{job_id}")
        job = _Job(job_id, tool.name, task, progress=context.on_update)
        self._jobs[job_id] = job
        if wait_budget is not None:
            try:
                await asyncio.wait([task], timeout=wait_budget)
            except asyncio.CancelledError:
                await self.kill(job_id)
                raise
            if task.done():
                del self._jobs[job_id]
                if task.cancelled():
                    return make_result(
                        "Command aborted", is_error=True, details={"code": "TOOL_ABORTED"}
                    )
                return task.result()
        job.progress = None
        job.notify = True
        job.promoted = wait_budget is not None and soft is not None and wait_budget >= soft
        return job.snapshot()

    def _find(self, job_id: str) -> _Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise ValueError(f"当前会话没有任务 {job_id}")
        return job

    def listing(self) -> list[JsonValue]:
        return [
            {"job_id": job.id, "tool": job.name, "status": job.status}
            for job in self._jobs.values()
        ]

    async def output(
        self, job_id: str, *, wait: float = 0, signal: AbortHandle | None = None
    ) -> ToolResult:
        job = self._find(job_id)
        deadline = time.monotonic() + (min(seconds(wait), 30) if wait else 0)
        while not job.task.done() and (remaining := deadline - time.monotonic()) > 0:
            if signal is not None and signal.aborted:
                raise RuntimeError("等待已中止")
            await asyncio.wait([job.task], timeout=min(remaining, 0.1))
        return job.snapshot()

    async def kill(self, job_id: str) -> ToolResult:
        job = self._find(job_id)
        job.notify = False
        if not job.task.done():
            if not job.task.cancelling():
                job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        return job.snapshot()

    async def cancel_all(self) -> None:
        await asyncio.gather(
            *(self.kill(job.id) for job in self._jobs.values() if not job.task.done())
        )

    async def close(self) -> None:
        self._closed = True
        await self.cancel_all()


class JobTool:
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    constrained_sampling: ConstrainedSampling | None = None
    prompt_guidelines: str | None = None

    def __init__(
        self, manager: JobManager, name: Literal["job_list", "job_output", "job_kill"]
    ) -> None:
        self.manager = manager
        self.label = self.name = name
        self.description = {
            "job_list": "List this session's background jobs and their status.",
            "job_output": (
                "Read a job's output. Returns immediately by default; wait=true waits up to "
                "30 seconds without stopping the job."
            ),
            "job_kill": "Stop a background job and reclaim its process.",
        }[name]
        self.prompt_snippet: str | None = self.description
        self.read_only = name != "job_kill"
        self.category: ToolCategory = "read" if self.read_only else "exec"
        properties: dict[str, JsonValue] = {}
        if name != "job_list":
            properties["job_id"] = {"type": "string"}
        if name == "job_output":
            properties.update(
                {
                    "wait": {"type": "boolean"},
                    "timeout": {
                        "type": "number",
                        "description": "Seconds to wait, at most 30",
                    },
                }
            )
        self.parameters = JsonSchemaObject(
            properties=properties,
            required=("job_id",) if properties else (),
            additional_properties=False,
        )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("参数必须是对象")
        return cast(dict[str, JsonValue], args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        if self.name == "job_list":
            rows = self.manager.listing()
            return make_result(
                json.dumps(rows, ensure_ascii=False), structured_content={"jobs": rows}
            )
        key = params.get("job_id")
        if not isinstance(key, str) or not key:
            raise ValueError("需要 job_id")
        if self.name == "job_kill":
            return await self.manager.kill(key)
        wait = params.get("wait", False)
        if not isinstance(wait, bool):
            raise ValueError("wait 必须为布尔值")
        return await self.manager.output(
            key, wait=seconds(params.get("timeout", 30)) if wait else 0, signal=context.signal
        )
