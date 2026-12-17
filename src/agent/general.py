"""通用 agent 门面: 领域声明 + 通用能力的一次性装配.

GeneralAgent 继承 Runtime, 在构造时把与领域无关的能力全部接好:
- 工具注册: 领域工具 + 子代理四工具 + 任务板七工具 + 定时任务四工具 + IM 四工具;
- 上下文与压缩: 模型 context_window 有值时按阈值自动压缩, 默认裁旧工具结果;
- 会话历史/续跑/系统提示/思考档位/流式输出: 沿用 Runtime;
- 技能读取: skills 非空时自动挂 SkillTool, 不传则不挂;
- 扩展插件: 扩展注册的工具/命令/钩子/提示段照常合并;
- 工具权限: 按工具名声明 allow/ask/deny, 未声明时回退到既有类别与外壳审批模式;
- 子代理与任务板: 自动建注册表/管理器与启用的任务板, 并登记 lead.

领域 agent 只负责提供 AgentProfile; 本文件不出现任何具体领域.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path

from agent.loop import BeforeToolCallContext, BeforeToolCallHook, BeforeToolCallResult
from agent.permissions import Permissions
from ai.message import JsonValue
from ai.providers.config import ProviderError, find_model, find_provider
from ai.stream import StreamFn
from ai.tool import AbortHandle, Tool

from .agents import (
    LEAD_NAME,
    AgentDescriptor,
    AgentHandle,
    AgentRegistry,
    AgentScope,
    SubagentManager,
)
from .extensions import ExtensionRegistry, load_extensions
from .im import ImHistoryTool, ImReadTool, ImReplyTool, ImSendTool, ImService
from .multiagent import (
    ListAgentsTool,
    SendMessageTool,
    SubagentTool,
    TeamTaskAddTool,
    TeamTaskClaimTool,
    TeamTaskCompleteTool,
    TeamTaskListTool,
    TeamTaskReassignTool,
    TeamTaskReleaseTool,
    TeamTaskReopenTool,
    WaitAgentTool,
)
from .plugins import prune_tool_results
from .profile import AgentProfile, ToolApproval
from .runtime import Runtime
from .schedule import (
    ScheduleCreateTool,
    ScheduleEditTool,
    ScheduleListTool,
    ScheduleService,
    ScheduleViewTool,
)
from .session import SessionStore
from .skills import SkillCatalog
from .team import TeamBoard

# 外壳的确认回调: 收到工具名与参数, 返回是否允许执行; 可同步也可异步.
type ConfirmTool = Callable[[str, dict[str, JsonValue]], bool | Awaitable[bool]]
# 按 (provider, model) 造子代理用的流; 不给时由子代理管理器走默认供应商.
type StreamFor = Callable[[str, str], StreamFn]

_CONFIRM_CATEGORIES: frozenset[str] = frozenset(("write", "exec"))


class GeneralAgent(Runtime):
    """一个配好通用能力的会话 Runtime.

    构造参数里只有 profile 是领域相关的; 其余都是外壳与宿主传入的连接信息.
    """

    def __init__(
        self,
        *,
        profile: AgentProfile,
        stream: StreamFn,
        provider: str,
        model: str,
        cwd: str = ".",
        session: SessionStore | None = None,
        permissions: Permissions | None = None,
        thinking_level: str | None = None,
        system: str = "",
        extensions: ExtensionRegistry | Sequence[str | Path] | None = None,
        skills: SkillCatalog | Sequence[str | Path] | None = None,
        confirm: ConfirmTool | None = None,
        stream_factory: StreamFor | None = None,
        schedule: ScheduleService | None = None,
        im: ImService | None = None,
        context_window: int | None = None,
        prune_tools: bool = True,
    ) -> None:
        self._profile = profile
        self._schedule = schedule
        self._im = im
        effective_permissions = permissions or Permissions()
        registry = _load_extension_registry(extensions)
        # 领域工具按审批模式先过滤: read-only 只保留只读工具, 与旧外壳一致.
        profile_tools: dict[str, Tool] = {}
        for tool in profile.tools:
            if effective_permissions.mode == "read-only" and tool.category != "read":
                continue
            _add_tool(profile_tools, tool)

        subagent_registry = AgentRegistry()
        stream_for: Callable[[str, str, str], StreamFn] | None
        if stream_factory is not None:

            def _stream_for(_name: str, child_provider: str, child_model: str) -> StreamFn:
                return stream_factory(child_provider, child_model)

            stream_for = _stream_for
        else:
            stream_for = None
        manager = SubagentManager(
            registry=subagent_registry,
            tools=profile_tools,
            extensions=registry,
            skills=skills,
            permissions=effective_permissions,
            stream_for=stream_for,
        )
        board = TeamBoard(session=session, enabled=True)
        generic: dict[str, Tool] = {}
        for tool in (
            SubagentTool(manager),
            SendMessageTool(manager),
            ListAgentsTool(manager),
            WaitAgentTool(manager),
            TeamTaskAddTool(board),
            TeamTaskClaimTool(board),
            TeamTaskCompleteTool(board),
            TeamTaskReleaseTool(board),
            TeamTaskReopenTool(board),
            TeamTaskReassignTool(board),
            TeamTaskListTool(board),
        ):
            _add_tool(generic, tool)
        if schedule is not None:
            for tool in (
                ScheduleCreateTool(schedule),
                ScheduleListTool(schedule),
                ScheduleViewTool(schedule),
                ScheduleEditTool(schedule),
            ):
                _add_tool(generic, tool)
        if im is not None:
            for tool in (
                ImHistoryTool(im),
                ImReadTool(im),
                ImSendTool(im),
                ImReplyTool(im),
            ):
                _add_tool(generic, tool)
        tools: dict[str, Tool] = dict(profile_tools)
        for name, tool in generic.items():
            if name in tools or (
                effective_permissions.mode == "read-only" and tool.category != "read"
            ):
                if name in tools:
                    raise ValueError(f"工具名重复: {name}")
                continue
            tools[name] = tool

        known_tools: dict[str, Tool] = dict(tools)
        if registry is not None:
            known_tools.update(registry.tools())
        approval_hook = _approval_hook(
            profile=profile,
            known_tools=known_tools,
            permissions=effective_permissions,
            confirm=confirm,
        )
        resolved_system = profile.system
        if system.strip():
            resolved_system = f"{profile.system}\n\n{system}" if profile.system.strip() else system
        resolved_context = context_window
        if resolved_context is None:
            resolved_context = _model_context_window(provider, model)
        super().__init__(
            stream=stream,
            provider=provider,
            model=model,
            system=resolved_system,
            tools=tools,
            permissions=effective_permissions,
            session=session,
            cwd=cwd,
            thinking_level=thinking_level,
            extensions=registry,
            skills=skills,
            context_window=resolved_context,
            transform_context=prune_tool_results() if prune_tools else None,
            before_tool_call=approval_hook,
        )
        self._subagent_registry = subagent_registry
        self._subagent_manager = manager
        self._team_board = board
        subagent_registry.register(
            AgentHandle(
                descriptor=AgentDescriptor(
                    name=LEAD_NAME,
                    parent=None,
                    provider=provider,
                    model=model,
                    cwd=cwd,
                    preset=None,
                    session_path=str(session.path) if session is not None else "",
                ),
                runtime=self,
                session=session,
                scope=AgentScope(
                    tools=profile_tools,
                    extensions=registry,
                    skills=skills,
                    permissions=effective_permissions,
                ),
            )
        )

    @property
    def profile(self) -> AgentProfile:
        return self._profile

    @property
    def subagent_manager(self) -> SubagentManager:
        return self._subagent_manager

    @property
    def team_board(self) -> TeamBoard:
        return self._team_board

    @property
    def schedule(self) -> ScheduleService | None:
        return self._schedule

    @property
    def im(self) -> ImService | None:
        return self._im

    @property
    def tool_names(self) -> tuple[str, ...]:
        """当前已装配的工具名, 供外壳与测试观察; 不含扩展自动追加的工具."""
        return tuple(self._tools)


def _add_tool(target: dict[str, Tool], tool: Tool) -> None:
    if tool.name in target:
        raise ValueError(f"工具名重复: {tool.name}")
    target[tool.name] = tool


def _load_extension_registry(
    extensions: ExtensionRegistry | Sequence[str | Path] | None,
) -> ExtensionRegistry | None:
    if isinstance(extensions, ExtensionRegistry):
        return extensions
    if extensions:
        return load_extensions([Path(path) for path in extensions])
    return None


def _model_context_window(provider: str, model: str) -> int | None:
    """从模型配置取上下文窗口; 未登记的供应商或模型返回 None, 不触发压缩."""
    try:
        config = find_provider(provider)
        return find_model(config, model).context_window
    except ProviderError:
        return None


async def _ask(confirm: ConfirmTool, name: str, args: dict[str, JsonValue]) -> bool:
    outcome = confirm(name, args)
    if inspect.isawaitable(outcome):
        return bool(await outcome)
    return bool(outcome)


def _approval_hook(
    *,
    profile: AgentProfile,
    known_tools: Mapping[str, Tool],
    permissions: Permissions,
    confirm: ConfirmTool | None,
) -> BeforeToolCallHook:
    """按工具名声明优先, 未声明的回退到类别与外壳审批模式.

    领域声明 ask 时必须有确认通道, 没有通道直接拒绝. 既有类别规则保持原外壳
    语义: 外壳审批模式为 ask 且有确认通道才问, 没有通道时放行 (与旧实现一致).
    """

    async def hook(
        context: BeforeToolCallContext, signal: AbortHandle
    ) -> BeforeToolCallResult | None:
        del signal
        name = context.tool_call.name
        policy: ToolApproval | None = profile.approvals.get(name)
        tool = known_tools.get(name)
        category = tool.category if tool is not None else "read"
        if policy == "deny":
            return BeforeToolCallResult(block=True, reason=f"领域声明禁止调用工具 {name}")
        if policy == "ask":
            if confirm is None:
                return BeforeToolCallResult(
                    block=True,
                    reason=f"工具 {name} 需要人工审批, 但当前外壳没有确认通道",
                )
            if await _ask(confirm, name, context.args):
                return None
            return BeforeToolCallResult(block=True, reason=f"用户拒绝对 {name} 的执行")
        if policy == "allow":
            return None
        if category in _CONFIRM_CATEGORIES and permissions.mode == "ask" and confirm is not None:
            if await _ask(confirm, name, context.args):
                return None
            return BeforeToolCallResult(block=True, reason=f"用户拒绝对 {name} 的执行")
        return None

    return hook


__all__ = ("ConfirmTool", "GeneralAgent", "StreamFor")
