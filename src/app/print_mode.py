"""一次性打印模式. 订阅 Runtime 事件, 文本写 out, 思考与工具状态写 err.

不做交互界面, 也不在运行中插入消息; 只把一次 run 的结果按顺序放出来.
默认领域 agent 是内置 default profile (read/write/edit/bash/grep/find/ls);
--agent 可换成外部领域声明. 通用能力 (上下文, 会话, 技能, 压缩, 子代理,
任务板, 定时任务, IM, 权限) 由 GeneralAgent 统一装配. 打印模式没有确认通道,
所以需要确认的工具不会执行.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.session import JsonlBackend, SessionBackend, SessionStore
from agent.skills import SkillCatalog
from ai.event import AgentEvent, MessageEnd, MessageUpdate, ToolExecutionEnd, ToolExecutionStart
from ai.message import AssistantMessage, TextContent
from ai.providers.config import ProviderError
from ai.providers.registry import create_stream
from ai.stream import StreamFn

from .agents import (
    build_general_agent,
    resolve_agent_skills,
    resolve_profile,
    write_extension_errors,
)
from .credentials import credentials_env
from .host import AgentHost


@dataclass(frozen=True, slots=True, kw_only=True)
class PrintOptions:
    provider: str
    model: str
    # 领域 agent: 内置名 (default) 或外部声明路径.
    agent: str | AgentProfile = "default"
    prompt: str | None = None
    # 思考档位. None 表示不指定, 由供应商默认值决定.
    thinking: str | None = None
    session_path: str | None = None
    session_backend: SessionBackend = field(default_factory=JsonlBackend)
    cwd: str = "."
    system: str = ""
    # 写与执行的审批方式. 打印模式没有确认通道, ask 会拒绝调用.
    approval: ApprovalMode = "ask"
    sandbox: bool = False
    extensions: tuple[str, ...] = ()
    # 已加载的技能目录, 技能根目录序列, 或 None 表示按默认根发现.
    skills: SkillCatalog | Sequence[str | Path] | None = None
    timeout: float = 60.0


class _ThinkingLine:
    """把思考增量收在 err 的一行里. 首次加 [thinking] 前缀, 收尾补换行."""

    def __init__(self, err: TextIO) -> None:
        self._err = err
        self._open = False

    def write(self, text: str) -> None:
        if not self._open:
            self._err.write("[thinking] ")
            self._open = True
        self._err.write(text)
        self._err.flush()

    def close(self) -> None:
        if not self._open:
            return
        self._err.write("\n")
        self._err.flush()
        self._open = False


def _write_event(event: AgentEvent, out: TextIO, err: TextIO, thinking: _ThinkingLine) -> None:
    """助手文本写 out, 思考与工具状态写 err. 其它事件忽略."""
    if isinstance(event, MessageUpdate):
        if event.thinking_delta:
            thinking.write(event.thinking_delta)
        if event.delta:
            thinking.close()
            out.write(event.delta)
            out.flush()
    elif isinstance(event, MessageEnd) and isinstance(event.message, AssistantMessage):
        thinking.close()
        out.write("\n")
        out.flush()
    elif isinstance(event, ToolExecutionStart):
        err.write(f"[tool] {event.tool_name}\n")
        err.flush()
    elif isinstance(event, ToolExecutionEnd):
        status = "error" if event.result.is_error else "ok"
        err.write(f"[tool] {event.tool_name} {status}\n")
        if event.result.details == {"code": "AUTO_REVIEW_DENIED"}:
            for part in event.result.content:
                if isinstance(part, TextContent):
                    err.write(f"{part.text}\n")
        err.flush()


def _resolve_prompt(prompt: str | None) -> str:
    """显式 prompt 原样返回; None 或 "-" 读 stdin 并去掉尾部换行."""
    if prompt is not None and prompt != "-":
        return prompt
    return sys.stdin.read().rstrip("\r\n")


async def run_print(
    options: PrintOptions,
    *,
    stream: StreamFn | None = None,
    env: Mapping[str, str] | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """跑一次打印模式. 返回退出码: 0 成功, 1 运行失败, 2 参数或凭据问题."""
    prompt = _resolve_prompt(options.prompt)
    if not prompt:
        err.write("没有可发送的 prompt\n")
        err.flush()
        return 2

    if stream is None:
        if env is None:
            env = credentials_env(required=False)
        try:
            stream = create_stream(
                provider=options.provider,
                model=options.model,
                env=env,
                timeout=options.timeout,
            )
        except ProviderError as error:
            err.write(f"{error}\n")
            err.flush()
            return 2

    profile = resolve_profile(options.agent, options.cwd)
    skills = resolve_agent_skills(profile, options.skills, cwd=options.cwd)
    host = AgentHost(
        session_backend=options.session_backend,
        profile=profile,
        provider=options.provider,
        model=options.model,
        cwd=options.cwd,
        system=options.system,
        approval=options.approval,
        sandbox=options.sandbox,
        extensions=options.extensions,
        skills=skills,
        thinking=options.thinking,
    )
    session = SessionStore(options.session_path, cwd=options.cwd, backend=options.session_backend)
    runtime = build_general_agent(
        profile=profile,
        stream=stream,
        provider=options.provider,
        model=options.model,
        cwd=options.cwd,
        system=options.system,
        approval=options.approval,
        sandbox=options.sandbox,
        extensions=options.extensions,
        skills=skills,
        thinking=options.thinking,
        session=session,
        schedule=host.schedule,
        im=host.im,
    )
    write_extension_errors(runtime, err)

    thinking = _ThinkingLine(err)
    try:
        async for event in runtime.run(prompt):
            _write_event(event, out, err, thinking)
    finally:
        await runtime.close()

    if runtime.error_message is not None:
        err.write(f"{runtime.error_message}\n")
        err.flush()
        return 1
    return 0


__all__ = ("PrintOptions", "run_print")
