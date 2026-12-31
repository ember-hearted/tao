"""Runtime 底座. 会话、提示、压缩、扩展、技能、持久化与分支都在这里.

Agent 只跑循环; 本类把它的消息与事件接到磁盘与工程化能力上, 保留 Agent 门面
的全部构造参数与语义. 通用产品门面是 agent.general.GeneralAgent,
它在构造时装配工具, 压缩, 扩展, 技能, 多代理, 任务板与权限; 本类不绑定任何领域.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

from agent.agent import Agent, ManualAbort
from agent.loop import (
    AfterToolCallHook,
    BeforeToolCallHook,
    FinishTurnHook,
    GetApiKeyHook,
    PendingMessages,
    PrepareNextTurnHook,
    PrepareRequestHook,
    PullMessagesHook,
    QueueMode,
    ResolveStreamHook,
    StreamResolution,
    ToLlmHook,
    ToolExecutionMode,
    ToolRunner,
    TransformContextHook,
)
from agent.permissions import ApprovalMode, Permissions
from ai.event import AgentEvent, MessageEnd, RunIssue
from ai.message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.config import ProviderError, find_model, find_provider
from ai.sandbox import SandboxAdapter
from ai.stream import StreamFn, tool_declarations
from ai.tool import AbortHandle, Tool, ToolDeclaration

from .compaction import (
    DEFAULT_KEEP_RATIO,
    DEFAULT_THRESHOLD,
    CompactionResult,
    SummaryOutcome,
    build_summary_message,
    default_summarizer,
    estimate_tokens,
    keep_start_index,
    manual_start_index,
    plan_compaction,
    semantic_summary,
    should_compact,
    sliding_context,
    tokens_before,
    user_turn,
)
from .entry import CompactionEntry, Event, MessageEntry, Replace
from .extensions import (
    ComposedHooks,
    ExtensionHost,
    ExtensionRegistry,
    SessionHost,
    load_extensions,
)
from .projection import (
    AdapterDefaults,
    HeaderReason,
    ProjectionRegistry,
    RequestHeader,
    SurfaceEntry,
    SurfaceProjection,
    SurfaceState,
)
from .prompt import (
    FILE_TOOL_ORDER,
    LEGACY_ALIGNMENT_RULE,
    OUTPUT_LANGUAGE_DEFAULT,
    PROJECT_CONTEXT_NONE_HASH,
    PromptSection,
    PromptState,
    SectionRegistry,
    ToolLike,
    build_default_sections,
    default_section_registry,
    output_language_section,
    project_context_bundle,
    project_context_hash,
    project_context_reminder,
    project_context_removal,
    render_system_messages,
    tools_section,
)
from .session import ContextView, SessionError, SessionStore
from .skills import SkillCatalog, load_skills
from .skills.tool import SkillTool
from .titles import count_turns, generate_title, title_from_entries


@dataclass(frozen=True, slots=True)
class _CompactionPlan:
    prefix: list[Message]
    tail: list[Message]
    target: str | Replace  # 持久会话的首条保留消息 ID, 或内存事件区间。


def _default_now_ms() -> int:
    return int(time.time() * 1000)


def _last_complete_text(messages: list[Message]) -> str | None:
    """回放历史里最后一条 complete 系统消息的正文, 供压缩检查点保留强制提示."""
    text: str | None = None
    for message in messages:
        if not isinstance(message, SystemMessage) or not message.complete:
            continue
        if isinstance(message.content, str):
            text = message.content
        else:
            text = "".join(block.text for block in message.content)
    return text


def _last_project_context_hash(messages: Sequence[Message]) -> str | None:
    """历史里最后一条项目上下文提醒的指纹; 没有则 None.

    重开会话时靠它判断本轮是否还要注入, 避免同一条规则重复进入上下文.
    """
    value: str | None = None
    for message in messages:
        if not isinstance(message, UserMessage) or not isinstance(message.content, str):
            continue
        found = project_context_hash(message.content)
        if found is not None:
            value = found
    return value


def _replay_system_messages(
    messages: list[Message],
    tools: Mapping[str, Tool] | None = None,
    orders: Mapping[str, int] | None = None,
) -> tuple[str, dict[str, str], list[ToolDeclaration]]:
    """回放所有系统消息: 正文拼接, 段补丁按名覆盖或删除, 工具增删按名生效.

    complete 消息清空此前正文与段; 之后请求里不再追加合成的 tools 段,
    因为整份提示已由那条消息独占.
    """
    sections: dict[str, str] = {}
    replayed_tools: dict[str, Tool | ToolDeclaration] = {}
    complete = False
    for message in messages:
        if not isinstance(message, SystemMessage):
            continue
        if message.complete:
            complete = True
            sections.clear()
        for name, value in (message.sections or {}).items():
            if value is None:
                sections.pop(name, None)
            else:
                sections[name] = value
        for declaration in message.tools_added or []:
            replayed_tools[declaration.name] = declaration
        for name in message.tools_removed or []:
            replayed_tools.pop(name, None)
    effective_tools = dict(tools) if tools is not None else replayed_tools
    text = render_system_messages(messages, orders=orders)
    if effective_tools and not complete:
        tools_text = tools_section(list(effective_tools.values()))
        if tools_text:
            text = f"{text}\n\n{tools_text}" if text else tools_text
    return text, sections, cast(list[ToolDeclaration], list(effective_tools.values()))


def _prompt_registry(extensions: ExtensionRegistry | None) -> SectionRegistry:
    """默认八段加上扩展段. 扩展同名段覆盖默认段并保留自己的 order."""
    registry = default_section_registry()
    if extensions is not None:
        registry.merge(
            PromptSection(
                name=section.name,
                order=section.order,
                text=section.text,
                complete=section.complete,
            )
            for section in extensions.sections().values()
        )
    return registry


def _extension_registry(
    value: ExtensionRegistry | Sequence[str | Path] | None,
    *,
    host: ExtensionHost | None = None,
) -> ExtensionRegistry | None:
    """已加载注册表直接用; 目录列表现场加载; None 表示没有扩展."""
    if value is None or isinstance(value, ExtensionRegistry):
        return value
    return load_extensions([Path(path) for path in value], host=host)


def _skill_catalog(
    value: SkillCatalog | Sequence[str | Path] | None,
    *,
    cwd: str,
) -> SkillCatalog | None:
    """已加载目录直接用; 根目录列表现场加载; None 表示没有技能."""
    if value is None or isinstance(value, SkillCatalog):
        return value
    return load_skills(value, cwd=cwd)


def _adapter_defaults(provider: str, model: str) -> AdapterDefaults | None:
    """供应商注册表里该模型的默认元数据; 未登记的供应商(如测试假流)为 None."""
    try:
        config = find_provider(provider)
        info = find_model(config, model)
    except ProviderError:
        return None
    return AdapterDefaults(
        protocol=config.protocol,
        context_window=info.context_window,
        max_output=info.max_output,
        tools=info.tools,
        vision=info.supports_image,
    )


# 投影表只读且无状态, 进程内共用一份.
_SURFACE = SurfaceProjection()
_PROJECTIONS = ProjectionRegistry()
_PROJECTIONS.register(_SURFACE)


def _surface_state(events: Sequence[Event], leaf: str | None) -> SurfaceState:
    """把事件序列折成 surface 状态. 未知事件由投影跳过."""
    states = _PROJECTIONS.fold(events, leaf)
    return cast(SurfaceState, states[_SURFACE.name])


def _project_messages(events: Sequence[Event], leaf: str | None = None) -> list[Message]:
    """事件序列到消息序列的唯一投影入口."""
    messages = _SURFACE.messages(_surface_state(events, leaf))
    if messages and isinstance(head := messages[0], SystemMessage) and head.sections:
        rules = head.sections.get("rules")
        if rules and LEGACY_ALIGNMENT_RULE in rules.splitlines():
            cleaned = "\n".join(
                line for line in rules.splitlines() if line != LEGACY_ALIGNMENT_RULE
            )
            messages[0] = replace(head, sections={**head.sections, "rules": cleaned})
    return messages


def _memory_compaction_span(
    entries: list[SurfaceEntry],
    start: int,
) -> tuple[int, int]:
    """内存日志里要被摘要替换的 seq 区间.

    投影后的列表把全部 system/message 折成一个头部, 所以带系统的列表第 0 条
    不对应单条 surface 条目. start 按投影消息下标给出, 减去头部占位后得到要
    替换的正文条数. 只压完整条目; 尾部还有系统消息时不强行吞并, 宁可让头部
    在压缩后重建, 也不切掉保留区. 区间落点不能拆开 toolCall 与它的结果.
    """
    systems = [entry for entry in entries if isinstance(entry.message, SystemMessage)]
    bodies = [entry for entry in entries if not isinstance(entry.message, SystemMessage)]
    offset = 1 if systems else 0
    kept = max(0, start - offset)
    included = bodies[:kept]
    first_kept = bodies[kept]
    cutoff = included[-1].end_seq if included else entries[0].end_seq
    if systems and systems[-1].end_seq < first_kept.start_seq:
        cutoff = max(cutoff, systems[-1].end_seq)
    start_seq = entries[0].start_seq
    return start_seq, _trim_split_tool_call(entries, first_kept, start_seq, cutoff)


def _trim_split_tool_call(
    entries: list[SurfaceEntry],
    first_kept: SurfaceEntry,
    start_seq: int,
    cutoff: int,
) -> int:
    """区间末尾若只压了 toolCall 没压到它的结果, 退到调用消息之前."""
    if not isinstance(first_kept.message, ToolResultMessage):
        return cutoff
    call_seq = _tool_call_seq_for(entries, first_kept.message.tool_call_id)
    if call_seq is None or call_seq <= start_seq:
        return cutoff
    return min(cutoff, call_seq - 1)


def _tool_call_seq_for(entries: list[SurfaceEntry], tool_call_id: str) -> int | None:
    """找到某个工具调用的 seq; 没有对应调用消息时为 None."""
    for entry in entries:
        message = entry.message
        if not isinstance(message, AssistantMessage):
            continue
        for block in message.content:
            if isinstance(block, ToolCall) and block.id == tool_call_id:
                return entry.start_seq
    return None


class Runtime:
    """一个会话实例. messages 由事件流投影得到, 另有 Agent 运行臂与工程化外壳."""

    def __init__(
        self,
        *,
        stream: StreamFn,
        provider: str,
        model: str,
        system: str = "",
        tools: Mapping[str, Tool] | None = None,
        tool_order: Sequence[str] = FILE_TOOL_ORDER,
        extensions: ExtensionRegistry | Sequence[str | Path] | None = None,
        skills: SkillCatalog | Sequence[str | Path] | None = None,
        cwd: str = ".",
        now_ms: Callable[[], int] | None = None,
        session: SessionStore | None = None,
        session_id: str | None = None,
        permissions: Permissions | None = None,
        sandbox: SandboxAdapter | None = None,
        context_window: int | None = None,
        window_size: int | None = None,
        compact_threshold: float = DEFAULT_THRESHOLD,
        keep_ratio: float = DEFAULT_KEEP_RATIO,
        summarize: Callable[[list[Message]], str | SummaryOutcome] | None = None,
        to_llm: ToLlmHook | None = None,
        transform_context: TransformContextHook | None = None,
        prepare_request: PrepareRequestHook | None = None,
        prepare_next_turn: PrepareNextTurnHook | None = None,
        finish_turn: FinishTurnHook | None = None,
        align_prompt: Callable[[], str] | None = None,
        final_prompt: Callable[[], str] | None = None,
        before_tool_call: BeforeToolCallHook | None = None,
        after_tool_call: AfterToolCallHook | None = None,
        tool_runner: ToolRunner | None = None,
        tool_execution: ToolExecutionMode = "parallel",
        max_parallel_tool_calls: int = 8,
        queue_mode: QueueMode = "all",
        get_steering_messages: PullMessagesHook | None = None,
        get_follow_up_messages: PullMessagesHook | None = None,
        get_api_key: GetApiKeyHook | None = None,
        resolve_stream: ResolveStreamHook | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        auto_title_rounds: int | None = None,
        output_language: str = OUTPUT_LANGUAGE_DEFAULT,
    ) -> None:
        self._stream = stream
        self._provider = provider
        self._model = model
        self._cwd = cwd
        self._now_ms = now_ms or _default_now_ms
        # 没有会话时的内存事件流. 与磁盘事件同形, 是 messages 的唯一来源.
        self._memory_events: list[Event] = []
        self._memory_seq = 0
        self._memory_leaf: str | None = None
        # 后台子代理的收尾计数与等待者. 由 SubagentManager 经私有口维护.
        self._subagent_running = 0
        self._subagent_waiters: list[asyncio.Event] = []
        # 会话首条提示还没落盘时暂存这里; 落盘前它不算消息历史.
        self._pending_prompt: SystemMessage | None = None
        # 最近一次落盘的用户消息条目 id, 供外壳把本地气泡对到会话条目.
        self._user_entry_id: str | None = None
        self._session = session
        self._session_id = session_id
        if self._session_id is None and session is not None:
            header = session.header
            if header is not None:
                self._session_id = header.id
        # 没显式给档位时, 从会话里最近的 model/thinking 事件恢复.
        if thinking_level is None and session is not None:
            thinking_level = session.last_thinking_level()
        self._thinking_level = thinking_level
        self._output_language = output_language
        self._permissions = permissions or Permissions(mode="read-only")
        self._sandbox = sandbox
        if window_size is not None and (type(window_size) is not int or window_size <= 0):
            raise ValueError("window_size 必须是正整数")
        self._window_size = window_size
        self._context_window = context_window
        self._compacting: ManualAbort | None = None
        self._compact_threshold = compact_threshold
        self._keep_ratio = keep_ratio
        self._summarizer: Callable[[list[Message]], str | SummaryOutcome] = (
            summarize or default_summarizer
        )
        base_hooks = ComposedHooks(
            to_llm=to_llm,
            transform_context=transform_context,
            prepare_request=prepare_request,
            prepare_next_turn=prepare_next_turn,
            finish_turn=finish_turn,
            before_tool_call=before_tool_call,
            after_tool_call=after_tool_call,
        )
        self._extensions = _extension_registry(
            extensions, host=SessionHost(cwd=cwd, session=self._session)
        )
        self._skills = _skill_catalog(skills, cwd=cwd)
        self._hooks = (
            self._extensions.resolve_hooks(base_hooks)
            if self._extensions is not None
            else base_hooks
        )
        self._tool_execution: ToolExecutionMode = tool_execution
        self._max_parallel_tool_calls = max_parallel_tool_calls
        self._queue_mode: QueueMode = queue_mode
        self._alignment_prompt = align_prompt
        self._get_steering_messages = get_steering_messages
        self._get_follow_up_messages = get_follow_up_messages
        self._get_api_key = get_api_key
        self._resolve_stream = resolve_stream
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._tool_order = tuple(tool_order)
        self._auto_title_rounds = _positive_rounds(auto_title_rounds)
        self._tools: dict[str, Tool] = _ordered_tools(
            _merge_tools(tools, self._extensions, self._skills), self._tool_order
        )

        if self._permissions.mode == "read-only":
            self._tools = {
                name: tool for name, tool in self._tools.items() if tool.category == "read"
            }

        history = _project_messages(session.events(), session.leaf) if session is not None else []
        # 上一条项目上下文提醒的指纹. 重开会话时直接沿用, 首个 run 只有变化才注入.
        self._project_context_hash = _last_project_context_hash(history)
        self._last_route = next(
            ((m.provider, m.model) for m in reversed(history) if isinstance(m, AssistantMessage)),
            None,
        )
        # 请求头原因: 已有事件是重开会话, 否则是会话首条请求; 每次写后转 series.
        self._header_reason: HeaderReason = (
            "resume" if session is not None and session.events() else "initial"
        )
        # 段顺序表含扩展段; 回放持久化的段时按它渲染, 未知段排在后面按名字.
        self._section_registry = _prompt_registry(self._extensions)
        self._section_orders = self._section_registry.orders()
        complete_section = self._section_registry.complete()
        self._complete_text: str | None = (
            complete_section.text if complete_section is not None else _last_complete_text(history)
        )
        prompt_text, sections, restored_tools = _replay_system_messages(
            history, orders=self._section_orders
        )
        if sections:
            self._sections = sections
        elif prompt_text or self._complete_text is not None:
            self._sections = {}
        else:
            self._sections = build_default_sections(
                cwd=cwd,
                tools=list(self._tools.values()) or restored_tools,
                system=system,
                skills=self._skills,
                output_language=self._output_language,
            )
            if self._extensions is not None:
                self._sections.update(
                    {
                        section.name: section.text
                        for section in self._extensions.sections().values()
                        if not section.complete
                    }
                )
        if complete_section is not None:
            # complete 扩展段独占整份提示, 默认段与已持久化段都让位.
            self._sections = {}
        elif self._complete_text is None:
            if self._tools:
                self._refresh_tools_section()
            elif restored_tools and not self._sections.get("tools"):
                self._set_tools_section(restored_tools)
            language = output_language_section(self._output_language)
            if self._sections.get("output_language") != language:
                if history:
                    self.update_prompt({"output_language": language})
                else:
                    self._sections["output_language"] = language

        has_prompt = bool(history) and isinstance(history[0], SystemMessage)
        if complete_section is not None:
            initial = SystemMessage(
                content=complete_section.text,
                timestamp=self._now_ms(),
                tools_added=tool_declarations(self._tools) or restored_tools or None,
                complete=True,
            )
            self._persist(initial)
        elif not has_prompt:
            initial = self._initial_system_message(restored_tools)
            if session is None:
                self._persist(initial)
            else:
                # 会话文件仍到首个 run 或第一处提示修改才写.
                self._pending_prompt = initial
        self._agent = Agent(
            stream=stream,
            provider=provider,
            model=model,
            messages=self.messages,
            tools=self._tools,
            cwd=cwd,
            now_ms=self._now_ms,
            session_id=self._session_id,
            permissions=self._permissions,
            sandbox=sandbox,
            tool_runner=tool_runner,
            tool_execution=self._tool_execution,
            max_parallel_tool_calls=self._max_parallel_tool_calls,
            queue_mode=self._queue_mode,
            step_messages=self._step_messages,
            final_prompt=final_prompt,
            on_final_request=self._record_final_request,
            get_steering_messages=self._get_steering_messages,
            get_follow_up_messages=self._get_follow_up_messages,
            get_api_key=self._get_api_key,
            resolve_stream=self._resolve_stream,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            thinking_level=self._thinking_level,
            to_llm=self._hooks.to_llm,
            transform_context=self._windowed_transform
            if window_size
            else self._hooks.transform_context,
            prepare_request=self._request_hook(),
            prepare_next_turn=self._hooks.prepare_next_turn,
            finish_turn=self._hooks.finish_turn,
            before_tool_call=self._hooks.before_tool_call,
            after_tool_call=self._hooks.after_tool_call,
        )

    @property
    def aborted(self) -> bool:
        return self._agent.aborted

    @property
    def is_streaming(self) -> bool:
        """是否有一个 run 正在跑. run 结束(含失败与中止)后才变 False."""
        return self._agent.is_streaming

    @property
    def streaming_message(self) -> Message | None:
        """当前流式消息的快照; 没有正在生成的消息时为 None."""
        return self._agent.streaming_message

    @property
    def pending_tool_calls(self) -> frozenset[str]:
        """正在执行的工具调用 id 集合. 返回只读快照."""
        return self._agent.pending_tool_calls

    @property
    def rate_limit_until(self) -> int | None:
        return self._agent.rate_limit_until

    @property
    def error_message(self) -> str | None:
        """最近一次失败或中止的助手轮次的错误文本; 没有则为 None."""
        return self._agent.error_message

    def _request_hook(self) -> PrepareRequestHook | None:
        return self._hooks.prepare_request

    @property
    def session(self) -> SessionStore | None:
        return self._session

    @property
    def _available_tools(self) -> Mapping[str, Tool]:
        return self._tools

    @property
    def tool_labels(self) -> dict[str, str]:
        return {
            name: tool.label for name, tool in self._available_tools.items() if tool.label != name
        }

    @property
    def cwd(self) -> str:
        return self._cwd

    @property
    def session_empty(self) -> bool:
        return self._session is not None and self._session.is_empty()

    @property
    def approval_mode(self) -> ApprovalMode:
        return self._permissions.mode

    @property
    def output_language(self) -> str:
        return self._output_language

    def set_output_language(self, language: str) -> None:
        """改输出语言. 只更新提示段, 下一条请求生效, 不重开会话."""
        if language == self._output_language:
            return
        section = output_language_section(language)
        self._output_language = language
        if self._complete_text is not None or self._section_registry.complete() is not None:
            return
        self.update_prompt({"output_language": section})

    @property
    def thinking_level(self) -> str | None:
        """当前生效的思考档位. None 表示不指定, 由供应商默认值决定."""
        return self._thinking_level

    @property
    def auto_title_rounds(self) -> int | None:
        """自动更新会话标题的轮数间隔; None 表示关闭."""
        return self._auto_title_rounds

    def set_auto_title_rounds(self, rounds: int | None) -> None:
        """开关自动标题并设定间隔轮数; 下一轮结束时生效."""
        self._auto_title_rounds = _positive_rounds(rounds)

    def set_session_title(self, title: str | None) -> bool:
        """把显式标题写进当前会话内容; 没有会话时返回 False 由调用方落盘."""
        if self._session is None:
            return False
        self._session.set_session_info(title)
        return True

    @property
    def session_id(self) -> str | None:
        """当前会话身份; 新会话在首条事件落盘生成 header id 后才有值."""
        return self._session_id

    def session_host(self) -> SessionHost:
        """为独立工具绑定当前会话, 不附带交互、派生或补全能力。"""
        return SessionHost(cwd=self._cwd, session=self._session)

    @property
    def extensions(self) -> ExtensionRegistry | None:
        """本次构造加载的扩展注册表; 没有扩展时为 None. 只读, 不重复加载."""
        return self._extensions

    @property
    def skills(self) -> SkillCatalog | None:
        """本次构造加载的技能目录; 没有技能时为 None. 只读, 不重复加载."""
        return self._skills

    @property
    def pending(self) -> PendingMessages:
        """两条排队队列. 由 Agent 持有, 本类只转交."""
        return self._agent.pending

    @property
    def context_window(self) -> int | None:
        return self._context_window

    @property
    def messages(self) -> list[Message]:
        """当前上下文消息. 每次读都从事件流重新投影, 没有第二份消息列表."""
        return _project_messages(self._event_source(), self.projection_leaf)

    def history(self) -> ContextView:
        if self._session:
            return self._session.history()
        return ContextView(messages=self.messages, summary=None, entries=[])

    def context(self) -> ContextView:
        """当前发给模型的上下文视图, message_ids 与 history() 同样是条目 id."""
        if self._session:
            return self._session.context()
        return ContextView(messages=self.messages, summary=None, entries=[])

    @property
    def last_user_entry_id(self) -> str | None:
        """最近一轮的用户消息条目 id; 没有用户消息时为 None."""
        return self._user_entry_id

    def history_messages(self) -> list[Message]:
        """面向用户的会话历史, 不受请求滑窗与磁盘压缩影响."""
        return self.history().messages

    def branch_messages(self) -> list[Message]:
        """当前分支上的原始消息, 包含已被上下文压缩的记录。"""
        if self._session is None:
            return self.messages
        return [
            entry.message for entry in self._session.branch() if isinstance(entry, MessageEntry)
        ]

    @property
    def prompt_text(self) -> str:
        """当前提示渲染出来的样子. 唯一来源是回放后的系统消息."""
        text, _, _ = _replay_system_messages(
            self.messages, self._tools, orders=self._section_orders
        )
        return text

    async def steer(self, text: str) -> None:
        """插一句. 只会落在当前工具批之后, 不会打断正在跑的工具."""
        await self._agent.steer(text)

    async def follow_up(self, text: str) -> None:
        """补一句. 只在循环本来要停时才生效."""
        await self._agent.follow_up(text)

    async def abort(self) -> None:
        if self._compacting is not None:
            self._compacting.abort()
            return
        await self._agent.abort()

    @property
    def resolved_streams(self) -> tuple[StreamResolution, ...]:
        """每次请求前 resolve_stream 解析出的流快照, 只读."""
        return self._agent.resolved_streams

    async def wait_for_idle(self) -> None:
        """等到当前 run 与全部后台子代理都收尾; 都空闲时立即返回.

        子代理收尾时追加通知并唤醒这里的等待者, 所以父代理不需要轮询.
        """
        while True:
            await self._agent.wait_for_idle()
            if self._subagent_running == 0:
                return
            waiter = asyncio.Event()
            self._subagent_waiters.append(waiter)
            await waiter.wait()

    def _subagent_started(self) -> None:
        """记一个后台子代理开跑. 之后的 wait_for_idle 要连它一起等."""
        self._subagent_running += 1

    def _subagent_settled(self) -> None:
        """记一个子代理收尾. 最后一个收尾时唤醒全部父等待者."""
        self._subagent_running -= 1
        if self._subagent_running > 0:
            return
        waiters, self._subagent_waiters = self._subagent_waiters, []
        for waiter in waiters:
            waiter.set()

    async def cancel_tool_call(self, tool_call_id: str) -> None:
        """取消尚未执行的工具调用, 结果为空; 已开始执行的不受影响."""
        await self._agent.cancel_tool_call(tool_call_id)

    def set_model(self, provider: str, model: str) -> None:
        """换模型. 落一条 model_change 条目, 下一条请求生效."""
        if provider == self._provider and model == self._model:
            return
        self._provider = provider
        self._model = model
        self._ensure_session_prompt()
        self._agent.set_model(provider, model)
        if self._session is not None:
            self._session.append_model_change(provider, model, self._thinking_level)
        self._persist_header("change")
        self._header_reason = "series"

    def set_stream(self, stream: StreamFn) -> None:
        """换流函数. 下一条请求生效; 不写事件, 不动会话与消息."""
        self._stream = stream
        self._agent.set_stream(stream)

    @property
    def stream(self) -> StreamFn:
        """当前请求用的流函数; 只读, 供同会话派生的内置运行复用."""
        return self._stream

    def set_thinking_level(self, level: str) -> None:
        """换思考档位. 落一条 model/thinking 条目, 下一条请求生效.

        只追加事件, 不改已有条目; 与 set_model 不同, 不立刻写请求头, 档位会随
        下一条请求的请求头落盘.
        """
        if level == self._thinking_level:
            return
        self._thinking_level = level
        self._agent.set_thinking_level(level)
        if self._session is not None:
            self._session.append_thinking_level_change(level)

    def _settings_notice(self, text: str) -> UserMessage:
        notice = UserMessage(
            settings_notice=True,
            content=f'<system-reminder kind="settings-change">\n{text}\n</system-reminder>',
            timestamp=self._now_ms(),
        )
        self._persist(notice)
        return notice

    def _step_messages(self) -> list[Message]:
        previous = self._last_route
        route = (self._provider, self._model)
        self._last_route = route
        if previous is None or previous == route:
            return []
        old, new = previous[1], route[1]
        if previous[0] != route[0]:
            old, new = "/".join(previous), "/".join(route)
        return [
            self._settings_notice(
                f"Model switched. Previous replies were generated by {old}; "
                f"now continuing with {new}."
            )
        ]

    def _record_final_request(self, provider: str, model: str, system: SystemMessage) -> None:
        self._persist_header("series", route=(provider, model), system_message=system)

    def _persist_header(
        self,
        reason: HeaderReason,
        *,
        route: tuple[str, str] | None = None,
        system_message: SystemMessage | None = None,
        phase: Literal["alignment", "final_answer"] | None = None,
    ) -> None:
        provider, model = route or (self._provider, self._model)
        header = RequestHeader(
            provider=provider,
            model=model,
            tools=() if system_message is not None else tuple(sorted(self._available_tools)),
            system_message=system_message,
            phase=phase,
            reason=reason,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            thinking_level=self._thinking_level,
            context_window=self._context_window,
            adapter=_adapter_defaults(provider, model),
        )
        self._log_event("request/header", header.to_dict())

    def _log_event(self, kind: str, payload: dict[str, JsonValue]) -> None:
        event = Event(type=kind, seq=None, at="", payload=payload, id="", parent_id=None)
        if self._session is not None:
            self._session.append_event(event)
        else:
            self._append_memory_event(event)

    def force_system_prompt(self, text: str) -> None:
        """强制替换整份提示: 追加一条 complete=True、全量正文、无段的 SystemMessage.

        先落暂存的首条提示, 保证这条 complete 消息排在它之后; 回放时它清空
        此前正文与段, 所以下一条请求与 prompt_text 都只剩新正文.
        """
        self._sections = {}
        self._complete_text = text
        self._ensure_session_prompt()
        message = SystemMessage(
            content=text, timestamp=self._now_ms(), sections=None, complete=True
        )
        self._persist(message)

    def remove_prompt_text(self, text: str) -> None:
        """只清理按提示构建器分隔符注入的完整段落, 不替换其它规则里的子串。"""
        if not text.strip():
            return
        block = re.compile(r"(?:\A|(?<=\n\n))" + re.escape(text.strip()) + r"(?:\n\n|\Z)")

        def remove(value: str) -> str:
            cleaned, count = block.subn("", value.strip())
            return cleaned.strip() if count else value

        patch: dict[str, str | None] = {
            name: cleaned or None
            for name, value in self._sections.items()
            if (cleaned := remove(value)) != value
        }
        body = self._complete_text
        if body is not None and (cleaned_body := remove(body)) != body:
            self._complete_text = cleaned_body
            state = PromptState(sections=self._sections)
            for name, value in patch.items():
                state.set_section(name, value)
            self._ensure_session_prompt()
            self._persist(self._current_system_message())
        elif patch:
            self.update_prompt(patch)

    def update_prompt(self, patch: dict[str, str | None]) -> None:
        """改若干段提示. 追加一条只带变更段的 SystemMessage.

        patch 里值为 None 表示删除该段. 下一条请求按会话回放得到新提示.
        """
        state = PromptState(sections=dict(self._sections))
        for name, text in patch.items():
            state.set_section(name, text)
        self._sections = state.snapshot()
        self._ensure_session_prompt()
        delta = SystemMessage(
            content="",
            timestamp=self._now_ms(),
            sections=dict(patch),
        )
        self._persist(delta)

    def update_tools(self, tools: Mapping[str, Tool]) -> None:
        """替换工具集. 追加一条只带工具增删的 SystemMessage."""
        old_names = set(self._tools)
        if self.approval_mode == "read-only":
            tools = {name: tool for name, tool in tools.items() if tool.category == "read"}
        new_tools = _ordered_tools(dict(tools), self._tool_order)
        declarations = tool_declarations(new_tools)
        added = [
            declaration
            for name, declaration in zip(new_tools, declarations, strict=True)
            if name not in old_names
        ]
        removed = [name for name in self._tools if name not in new_tools]
        if not added and not removed:
            return
        # 工具映射与 Agent 共享同一个 dict, 原地换内容才能让运行臂看到新工具.
        self._tools.clear()
        self._tools.update(new_tools)
        self._refresh_tools_section()
        self._ensure_session_prompt()
        delta = SystemMessage(
            content="",
            timestamp=self._now_ms(),
            tools_added=added or None,
            tools_removed=removed or None,
        )
        self._persist(delta)

    def fork(self, target_id: str) -> SessionStore:
        """从会话树上的目标条目派生一个新会话文件."""
        return self._require_session().fork(target_id)

    def clone(self) -> SessionStore:
        """把当前可见历史复制到一个新会话文件."""
        return self._require_session().clone()

    def labels(self) -> dict[str, str]:
        """条目 id 到最新标签的映射."""
        return self._require_session().labels()

    def _request_context(self, messages: list[Message]) -> list[Message]:
        return sliding_context(messages, self._window_size) if self._window_size else messages

    def _windowed_transform(
        self, messages: list[Message], signal: AbortHandle
    ) -> list[Message] | Awaitable[list[Message]]:
        window = self._request_context(messages)
        hook = self._hooks.transform_context
        return hook(window, signal) if hook else window

    @property
    def compacting(self) -> bool:
        return self._compacting is not None

    def compact(self) -> bool:
        """同步嵌入入口保留本地或显式摘要器; 交互命令使用 compact_context。"""
        return self._compact_sync(None)

    def maybe_compact(self) -> bool:
        keep = self._auto_budget(self._request_context(self.messages))
        return keep is not None and self._compact_sync(keep)

    def _auto_budget(self, messages: list[Message]) -> int | None:
        if self._context_window is None or not should_compact(
            messages, self._context_window, self._compact_threshold
        ):
            return None
        return int(self._context_window * self._keep_ratio)

    def _compact_sync(self, keep_tokens: int | None) -> bool:
        if self.compacting or self.is_streaming:
            return False
        plan = self._compaction_plan(keep_tokens)
        if plan is None:
            return False
        outcome = self._custom_summary(plan.prefix)
        if not outcome.text.strip():
            return False
        self._commit_summary(plan, outcome)
        return True

    async def compact_context(self, keep_tokens: int | None = None) -> CompactionResult:
        """在工作线程等模型, 回到会话循环后校验并提交同一段历史。"""
        if self.compacting or self.is_streaming:
            return CompactionResult("busy")
        plan = self._compaction_plan(keep_tokens)
        if plan is None:
            return CompactionResult("empty")
        old = estimate_tokens(plan.prefix)
        custom = self._summarizer is not default_summarizer
        if not custom and old <= estimate_tokens([build_summary_message("")]):
            return CompactionResult("unchanged")
        leaf = self.projection_leaf
        signal = self._compacting = ManualAbort()
        manual = keep_tokens is None
        started = False
        committed = False
        status = "error"
        try:
            if manual and self._session is not None:
                self._start_compaction()
                started = True
            if custom:
                outcome = self._custom_summary(plan.prefix)
            else:
                outcome = await semantic_summary(
                    plan.prefix, self.stream, signal, self._context_window
                )
            if signal.aborted:
                status = "aborted"
                return CompactionResult(status)
            if outcome is None or not outcome.text.strip():
                status = "empty"
                return CompactionResult(status)
            if leaf != self.projection_leaf:
                status = "changed"
                return CompactionResult(status)
            new = estimate_tokens([build_summary_message(outcome.text)])
            if not custom and new >= old:
                status = "unchanged"
                return CompactionResult(status)
            tail = estimate_tokens(plan.tail)
            self._commit_summary(
                plan,
                outcome,
                folded=len(plan.prefix),
                tokens_after=new + tail,
            )
            committed = True
            status = "fallback" if outcome.fallback_reason else "custom" if custom else "model"
            return CompactionResult(status, len(plan.prefix), old + tail, new + tail)
        finally:
            self._compacting = None
            if started and not committed:
                self._end_compaction(status)

    def _refresh_project_context(self) -> None:
        """重读项目上下文, 与上一条提醒的指纹不同才注入一条 user 消息.

        首次有文件注入正文; 文件内容变化注入新正文; 文件从有到无注入 removal;
        指纹相同不重复注入. 没有历史且没有文件时什么都不写.
        """
        bundle = project_context_bundle(self._cwd)
        current = bundle.hash if bundle.text else PROJECT_CONTEXT_NONE_HASH
        if current == self._project_context_hash:
            return
        if bundle.text:
            content = project_context_reminder(bundle.text, bundle.hash)
        elif self._project_context_hash is None:
            return
        else:
            content = project_context_removal()
        self._project_context_hash = current
        self._persist(UserMessage(content=content, timestamp=self._now_ms()))

    async def run(
        self,
        user_text: str | list[TextContent | ImageContent] | UserMessage | None = None,
        *,
        trusted_input: bool = True,
        edit_entry_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """跑一次 run. 给了用户内容就先记一条用户消息, 有会话就同时落盘.

        内容可以是纯文本, 也可以是文本块与图片块的有序列表 (Web 外壳发图时用).
        项目上下文在用户内容之前注入或更新; 每个 run 都重读文件, 只在不一致时
        才追加一条 user 角色 system-reminder.

        edit_entry_id 给定时把那条用户消息原位改成 user_text 并删掉它之后的旧消息,
        不追加新消息; 那一轮从被编辑的消息重新开始.
        """
        if self.compacting:
            raise RuntimeError("正在压缩上下文, 请稍后再试")
        self._ensure_session_prompt()
        if edit_entry_id is None:
            self._refresh_project_context()
        # 只在输入边界提取授权。项目提示、摘要、工具通知也可能是 user 角色。
        review_input = "" if trusted_input else None
        human_turn = False
        self._user_entry_id = None
        if user_text is not None:
            message = (
                user_text
                if isinstance(user_text, UserMessage)
                else UserMessage(content=user_text, timestamp=self._now_ms())
            )
            human_turn = user_turn(message)
            if (
                trusted_input
                and not message.settings_notice
                and self.approval_mode == "auto-review"
            ):
                review_input = message.original_text
            if edit_entry_id is None:
                self._user_entry_id = self._persist(message)
            else:
                self.edit_user_message(edit_entry_id, message)
                self._user_entry_id = edit_entry_id
                # 被删掉的旧消息里可能含项目上下文提醒, 按剩余历史重算再补.
                self._project_context_hash = _last_project_context_hash(self.messages)
                self._refresh_project_context()
        # 每轮先折叠一次窗外历史. 工具循环只需处理窗口内新增的插话.
        snapshot = self._request_context(self.messages)
        keep = self._auto_budget(snapshot)
        if keep is not None:
            result = await self.compact_context(keep)
            if result.status == "aborted":
                await self._agent.abort()
            if result.status in ("model", "fallback"):
                self._project_context_hash = _last_project_context_hash(self.messages)
                self._refresh_project_context()
            if result.applied or result.status == "changed":
                snapshot = self._request_context(self.messages)
        # 每条请求前落一条请求头事件; 之后的连续请求都记 series.
        self._persist_header(self._header_reason)
        self._header_reason = "series"
        # 传投影后的 list 快照: Agent 内部追加只改快照, 不改 Runtime 的权威状态.
        self._agent.messages = snapshot
        self._sync_session_id()

        def align_request(turn: int, injected: list[Message]) -> SystemMessage | None:
            initial = turn == 1 and trusted_input and human_turn
            if not self._alignment_prompt or not (initial or any(map(user_turn, injected))):
                return None
            prompt = self._alignment_prompt().strip()
            if not prompt:
                return None
            system = SystemMessage(
                content=prompt, timestamp=self._now_ms(), sections={"tools": None}
            )
            self._persist_header("series", system_message=system, phase="alignment")
            return system

        async for event in self._agent.run(
            thinking_level=self._thinking_level,
            review_input=review_input,
            align_request=align_request if self._alignment_prompt else None,
        ):
            if isinstance(event, RunIssue):
                self._log_event("run/issue", event.to_dict())
            elif isinstance(event, MessageEnd):
                entry_id = self._persist(event.message)
                if self._session is not None and isinstance(
                    event.message, (AssistantMessage, UserMessage)
                ):
                    event = replace(event, entry_id=entry_id)
            yield event
        if human_turn and not self.aborted:
            await self._maybe_auto_title()

    async def _maybe_auto_title(self) -> None:
        """到了设定的轮数就请模型重起一个标题, 作为 session_info 写回会话。"""
        rounds = self._auto_title_rounds
        session = self._session
        if rounds is None or session is None:
            return
        entries = session.branch()
        turns = count_turns(entries)
        if turns == 0 or turns % rounds:
            return
        messages = [entry.message for entry in entries if isinstance(entry, MessageEntry)]
        title = await asyncio.to_thread(generate_title, self._stream, messages)
        if title is None:
            return
        current = title_from_entries(entries)
        if current is not None and current.text == title:
            return
        session.set_session_info(title)

    def edit_user_message(self, target_id: str, message: UserMessage) -> None:
        """把 target_id 这条用户消息原位改成 message 的内容, 删掉它之后的旧消息."""
        self._require_session().edit_user_message(
            target_id, message.content, source_text=message.source_text
        )

    def rewind_user_message(self, target_id: str) -> None:
        """回退到 target_id 这条用户消息之前, 删掉它和它之后的旧消息."""
        self._require_session().rewind_user_message(target_id)
        self._project_context_hash = _last_project_context_hash(self.messages)
        self._user_entry_id = None

    def _require_session(self) -> SessionStore:
        if self._session is None:
            raise SessionError("当前 Runtime 没有会话")
        return self._session

    def _custom_summary(self, messages: list[Message]) -> SummaryOutcome:
        outcome = self._summarizer(messages)
        return SummaryOutcome(outcome) if isinstance(outcome, str) else outcome

    def _compaction_plan(self, keep_tokens: int | None) -> _CompactionPlan | None:
        if self._session is not None:
            return self._session_plan(keep_tokens)
        state = _surface_state(self._memory_events, None)
        messages = _SURFACE.messages(state)
        header = (
            1 if any(isinstance(entry.message, SystemMessage) for entry in state.entries) else 0
        )
        start = (
            header + manual_start_index(messages[header:])
            if keep_tokens is None
            else keep_start_index(messages, keep_tokens)
        )
        while header < start < len(messages) and isinstance(messages[start], ToolResultMessage):
            start -= 1
        if start <= header or start >= len(messages):
            return None
        start_seq, end_seq = _memory_compaction_span(state.entries, start)
        if header:
            start_seq = next(
                entry.start_seq
                for entry in state.entries
                if not isinstance(entry.message, SystemMessage)
            )
        return _CompactionPlan(
            messages[header:start], messages[start:], Replace(start_seq=start_seq, end_seq=end_seq)
        )

    def _session_plan(self, keep_tokens: int | None) -> _CompactionPlan | None:
        assert self._session is not None
        view = self._session.context()
        message_entries = [
            entry
            for entry in view.entries
            if isinstance(entry, MessageEntry) and not isinstance(entry.message, SystemMessage)
        ]
        if not message_entries:
            return None
        projection: list[Message] = []
        if view.summary is not None:
            projection.append(build_summary_message(view.summary))
        projection.extend(entry.message for entry in message_entries)
        start = (
            manual_start_index(projection)
            if keep_tokens is None
            else keep_start_index(projection, keep_tokens)
        )
        while 0 < start < len(projection) and isinstance(projection[start], ToolResultMessage):
            start -= 1
        keep_messages = len(projection) - start
        plan = plan_compaction(
            [entry.id for entry in message_entries],
            keep_messages,
            view.summary is not None,
        )
        if plan is None:
            return None
        start, first_kept = plan
        return _CompactionPlan(projection[:start], projection[start:], first_kept)

    def _commit_summary(
        self,
        plan: _CompactionPlan,
        outcome: SummaryOutcome,
        *,
        folded: int | None = None,
        tokens_after: int | None = None,
    ) -> None:
        if isinstance(plan.target, Replace):
            self._append_memory(build_summary_message(outcome.text), surface_op=plan.target)
        else:
            details: JsonValue = (
                {"fallback": outcome.fallback_reason} if outcome.fallback_reason else None
            )
            self._require_session().append_entry(
                CompactionEntry(
                    id="",
                    parent_id=None,
                    at="",
                    summary=outcome.text,
                    first_kept_entry_id=plan.target,
                    tokens_before=tokens_before(plan.prefix + plan.tail),
                    usage=outcome.usage,
                    system_message=self._current_system_message(),
                    details=details,
                    folded=folded,
                    tokens_after=tokens_after,
                )
            )
        self._project_context_hash = None

    def _start_compaction(self) -> None:
        session = self._require_session()
        session.append_event(
            Event(
                type="compaction/start",
                seq=None,
                at="",
                payload={"kind": "manual"},
                id="",
                parent_id=None,
            )
        )

    def _end_compaction(self, status: str) -> None:
        session = self._require_session()
        session.append_event(
            Event(
                type="compaction/end",
                seq=None,
                at="",
                payload={"status": status},
                id="",
                parent_id=None,
            )
        )

    def _set_tools_section(self, tools: Sequence[ToolLike]) -> None:
        section = tools_section(tools)
        if section:
            self._sections["tools"] = section
        else:
            self._sections.pop("tools", None)

    def _refresh_tools_section(self) -> None:
        self._set_tools_section(list(self._tools.values()))

    def _current_system_message(self) -> SystemMessage:
        declarations = tool_declarations(self._tools)
        return SystemMessage(
            content=self._complete_text or "",
            timestamp=self._now_ms(),
            sections=dict(self._sections) or None,
            tools_added=declarations or None,
            complete=self._complete_text is not None,
        )

    def _initial_system_message(self, restored_tools: list[ToolDeclaration]) -> SystemMessage:
        declarations = tool_declarations(self._tools) or restored_tools
        return SystemMessage(
            content="",
            timestamp=self._now_ms(),
            sections=dict(self._sections) or None,
            tools_added=declarations or None,
        )

    def _event_source(self) -> list[Event]:
        """当前唯一的事件来源: 有会话读磁盘事件, 没有就读内存事件流."""
        if self._session is not None:
            return self._session.events()
        return list(self._memory_events)

    def _ensure_session_prompt(self) -> None:
        """首个 run 或第一处提示修改之前, 把暂存的首条 SystemMessage 落盘一次."""
        if self._pending_prompt is None:
            return
        message = self._pending_prompt
        self._pending_prompt = None
        self._persist(message)

    def _sync_session_id(self) -> None:
        """新会话首条事件生成 header 后, 把 header id 补进本 Runtime 与 Agent 的工具上下文."""
        if self._session_id is not None or self._session is None:
            return
        header = self._session.header
        if header is None:
            return
        self._session_id = header.id
        self._agent.set_session_id(header.id)

    @property
    def projection_leaf(self) -> str | None:
        """投影沿哪个叶子回溯分支. 与会话的当前叶子保持一致."""
        if self._session is not None:
            return self._session.leaf
        return self._memory_leaf

    def _append_memory_event(self, event: Event) -> None:
        """往内存事件流追加一条 log-only 事件. 不产生条目, 但推进内存叶子.

        投影要沿叶子回溯才看得见这条事件的 seq, 替换区间才能把它当已知空洞.
        """
        seq = self._memory_seq + 1
        self._memory_seq = seq
        ident = f"mem-{seq}"
        self._memory_events.append(
            replace(event, seq=seq, id=ident, parent_id=self._memory_leaf, at="")
        )
        self._memory_leaf = ident

    def _append_memory(self, message: Message, *, surface_op: Replace | None = None) -> None:
        """往内存事件流追加一条消息事件. id/parent_id/seq 在这里分配."""
        seq = self._memory_seq + 1
        self._memory_seq = seq
        ident = f"mem-{seq}"
        entry = MessageEntry(id=ident, parent_id=self._memory_leaf, at="", message=message)
        self._memory_events.append(entry.to_event(seq=seq, surface_op=surface_op))
        self._memory_leaf = ident

    def _persist(self, message: Message) -> str:
        if self._session is not None:
            return self._session.append_message(message).id
        self._append_memory(message)
        assert self._memory_leaf is not None
        return self._memory_leaf


def _positive_rounds(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or value <= 0):
        raise ValueError("auto_title_rounds 必须是正整数")
    return value


def _ordered_tools(tools: Mapping[str, Tool], order: Sequence[str]) -> dict[str, Tool]:
    """按显式名字排序, 未列出的工具按名字升序排在后面. 未知名忽略."""
    ordered: dict[str, Tool] = {}
    for name in order:
        tool = tools.get(name)
        if tool is not None and name not in ordered:
            ordered[name] = tool
    for name in sorted(tools):
        if name not in ordered:
            ordered[name] = tools[name]
    return ordered


def _merge_tools(
    tools: Mapping[str, Tool] | None,
    extensions: ExtensionRegistry | None,
    skills: SkillCatalog | None,
) -> dict[str, Tool]:
    """用户工具打底, 叠加扩展工具, 有技能目录时再挂 skill 工具. 重名一律报错."""
    merged: dict[str, Tool] = dict(tools) if tools is not None else {}
    if extensions is not None:
        for name, tool in extensions.tools().items():
            if name in merged:
                raise ValueError(f"工具名重复: {name}")
            merged[name] = tool
    if skills is not None:
        if "skill" in merged:
            raise ValueError("工具名重复: skill")
        merged["skill"] = SkillTool(skills)
    return merged


__all__ = ("Runtime",)
