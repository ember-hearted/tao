"""投影层。事件日志只增不减, 视图由投影在内存里重放事件得到。

surface 投影把 user/message、assistant/message、tool/result、
system/message 四种事件折叠成消息序列。system/message 按 context() 相同的
段补丁与工具增删规则折成一个头部 SystemMessage; 其余消息保持事件顺序。

压缩事件折进同一投影: compaction/summary 把 first_kept 之前的表面
替换成一条摘要消息, first_kept 起的消息
原样保留; compaction/start 与 compaction/end 只维护未闭合事务的 busy 标记,
不吞后续事件。多个压缩按 seq 顺序叠加, 后一个覆盖前一个, 摘要只留最新一条。

Replace(start_seq, end_seq) 是影子替换: 替换消息接管被替换的 seq 区间,
区间必须被当前表面的条目完整覆盖, 且不能把 toolCall 与它的 tool/result 拆开。
request/header 事件不移动会话叶子, 由 RequestHeaderProjection 对全部事件折出
最新一条请求头, 只旁证请求参数, 不参与消息表面。未知 type 跳过, 不丢日志。
fold 是纯函数, 不写盘。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol, Self, cast

from ai.message import (
    AssistantMessage,
    JsonValue,
    Message,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)

from .compaction import build_summary_message
from .entry import ContextEditEntry, Event, Replace, event_to_entry
from .session import SessionError, _edited_message, _SystemReplay

# surface 投影覆盖的事件类型。其余类型(含未知 type)一律跳过。
_SURFACE_MESSAGE_TYPES: tuple[str, ...] = (
    "system/message",
    "user/message",
    "assistant/message",
    "tool/result",
)

# 请求头出现的原因。initial 是会话首条请求, change 是换模型后立即记录,
# resume 是重开会话后的首条请求, series 是同会话其后的连续请求。
type HeaderReason = Literal["initial", "change", "resume", "series"]


class ProjectionError(Exception):
    """事件序列无法折叠成一致视图。一律带区间或事件定位, 不吞。"""


class Projection[T](Protocol):
    """一个具名投影: 初始状态, 以及逐事件的纯折叠。"""

    @property
    def name(self) -> str: ...

    def initial(self) -> T: ...

    def apply(self, state: T, event: Event) -> T: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SurfaceEntry:
    """表面上的一条消息, 带它占的 seq 区间。"""

    start_seq: int
    end_seq: int
    message: Message
    # 产生这条表面的事件 id, 供压缩事件按 first_kept_entry_id 定位.
    id: str = ""
    # 被影子替换吞并的原条目 id, 替换后再按原 id 定位仍能找到这条.
    source_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SurfaceState:
    """surface 与压缩投影的折叠状态。entries 按 seq 区间升序排列。"""

    entries: list[SurfaceEntry] = field(default_factory=list[SurfaceEntry])
    # compaction/start 之后没有 compaction/end 或 summary 时为 True.
    busy: bool = False
    # 分支上已折叠但不在 surface 的事件 seq. 替换区间跨过这些 seq 不算留洞.
    vacant: tuple[int, ...] = ()


class SurfaceProjection:
    """把 surface 与 compaction 事件折叠成消息序列。"""

    @property
    def name(self) -> str:
        return "surface"

    def initial(self) -> SurfaceState:
        return SurfaceState()

    def apply(self, state: SurfaceState, event: Event) -> SurfaceState:
        # 压缩事务只影响 busy, 后面的事件照常折叠, 不因未闭合 start 而吞事件.
        if event.type == "compaction/start":
            return SurfaceState(entries=state.entries, busy=True, vacant=_vacant(state, event))
        if event.type == "compaction/end":
            return SurfaceState(entries=state.entries, busy=False, vacant=_vacant(state, event))
        if event.type == "compaction/summary":
            return _compact_surface(state, event)
        if event.type == "context/edit":
            return _apply_context_edit(state, event)
        if event.type not in _SURFACE_MESSAGE_TYPES:
            # 已知但非表面的 log-only 事件(如 request/header)占一个 seq 但无条目.
            if event.seq is None:
                return state
            return SurfaceState(
                entries=state.entries, busy=state.busy, vacant=_vacant(state, event)
            )
        if event.seq is None:
            raise ProjectionError(f"surface 事件 {event.type} 缺少 seq, 无法投影")
        message = _decode_surface_message(event)
        op = event.surface_op
        if isinstance(op, Replace):
            updated = _replace(state, op, message, event.id)
            # 产生替换的事件本身也占 seq 但不属于新条目的区间; 它已被折叠,
            # 后续替换跨过它时按 vacant 放行, 否则会误报留洞.
            return replace(updated, vacant=(*updated.vacant, event.seq))
        entry = SurfaceEntry(start_seq=event.seq, end_seq=event.seq, message=message, id=event.id)
        return SurfaceState(entries=[*state.entries, entry], busy=state.busy, vacant=state.vacant)

    def messages(self, state: SurfaceState) -> list[Message]:
        """系统消息折成头部, 其余消息保持表面顺序。"""
        replay = _SystemReplay()
        for entry in state.entries:
            if isinstance(entry.message, SystemMessage):
                replay.apply(entry.message)
        body: list[Message] = [
            entry.message for entry in state.entries if not isinstance(entry.message, SystemMessage)
        ]
        head = replay.build()
        if head is None:
            return body
        return [head, *body]


class ProjectionRegistry:
    """具名投影的集合。fold 只读事件, 不写盘, 不改 events。"""

    def __init__(self) -> None:
        self._projections: dict[str, Projection[object]] = {}

    def register[T](self, projection: Projection[T]) -> None:
        # 注册时擦除状态类型: 每个投影只读自己的状态, 由投影协议保证。
        self._projections[projection.name] = cast(Projection[object], projection)

    def fold(self, events: Sequence[Event], leaf: str | None = None) -> dict[str, object]:
        """沿 leaf 所在分支折叠事件, 返回投影名到最终状态。"""
        states: dict[str, object] = {
            name: projection.initial() for name, projection in self._projections.items()
        }
        for event in _branch_events(events, leaf):
            for name, projection in self._projections.items():
                states[name] = projection.apply(states[name], event)
        return states


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterDefaults:
    """供应商适配器的模型默认值。请求头用它旁证请求参数来自适配器还是调用方。"""

    protocol: str
    context_window: int
    max_output: int
    tools: bool
    vision: bool

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "protocol": self.protocol,
            "context_window": self.context_window,
            "max_output": self.max_output,
            "tools": self.tools,
            "vision": self.vision,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue]) -> Self:
        return cls(
            protocol=_header_str(data, "protocol"),
            context_window=_header_int(data, "context_window"),
            max_output=_header_int(data, "max_output"),
            tools=_header_bool(data, "tools"),
            vision=_header_bool(data, "vision"),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestHeader:
    """一条请求的参数快照。只落事件日志, 不进条目树, 不参与消息投影。

    绝不包含 api_key 或任何环境变量值; 密钥不落盘。
    """

    provider: str
    model: str
    tools: tuple[str, ...]
    reason: HeaderReason
    temperature: float | None = None
    max_tokens: int | None = None
    # 思考档位. None 表示当时没有指定.
    thinking_level: str | None = None
    context_window: int | None = None
    adapter: AdapterDefaults | None = None
    system_message: SystemMessage | None = None
    phase: Literal["alignment", "final_answer", "final_rewrite"] | None = None

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "provider": self.provider,
            "model": self.model,
            "tools": list(self.tools),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "thinking_level": self.thinking_level,
            "context_window": self.context_window,
            "adapter": self.adapter.to_dict() if self.adapter is not None else None,
            "reason": self.reason,
            **(
                {
                    "phase": self.phase or "final_answer",
                    "system_message": self.system_message.to_dict(),
                }
                if self.system_message is not None
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue]) -> Self:
        raw_tools = data.get("tools")
        if not isinstance(raw_tools, list):
            raise ValueError("字段 tools 应为字符串列表")
        tools: list[str] = []
        for item in cast(list[JsonValue], raw_tools):
            if not isinstance(item, str):
                raise ValueError("字段 tools 应为字符串列表")
            tools.append(item)
        raw_reason = data.get("reason")
        match raw_reason:
            case "initial" | "change" | "resume" | "series":
                reason: HeaderReason = raw_reason
            case _:
                raise ValueError(f"字段 reason 非法: {raw_reason!r}")
        system_message = None
        match data.get("phase"):
            case "alignment" | "final_answer" | "final_rewrite" as phase:
                raw_system = data.get("system_message")
                if not isinstance(raw_system, dict):
                    raise ValueError("收尾请求缺少 system_message 对象")
                system_message = SystemMessage.from_dict(cast(dict[str, JsonValue], raw_system))
            case _:
                phase = None
        raw_adapter = data.get("adapter")
        if raw_adapter is not None and not isinstance(raw_adapter, dict):
            raise ValueError("字段 adapter 应为对象或 null")
        adapter = (
            AdapterDefaults.from_dict(cast(dict[str, JsonValue], raw_adapter))
            if raw_adapter is not None
            else None
        )
        return cls(
            provider=_header_str(data, "provider"),
            model=_header_str(data, "model"),
            tools=tuple(tools),
            reason=reason,
            temperature=_header_optional_float(data, "temperature"),
            max_tokens=_header_optional_int(data, "max_tokens"),
            thinking_level=_header_optional_str(data, "thinking_level"),
            context_window=_header_optional_int(data, "context_window"),
            adapter=adapter,
            system_message=system_message,
            phase=phase,
        )


class RequestHeaderProjection:
    """把 request/header 事件折成最新一条请求头。

    请求头是文件级日志, 事件不像消息那样移动会话叶子, 因此不能只折当前分支;
    这里对传入的全部事件按顺序折叠, 后一条覆盖前一条。
    """

    @property
    def name(self) -> str:
        return "header"

    def initial(self) -> RequestHeader | None:
        return None

    def apply(self, state: RequestHeader | None, event: Event) -> RequestHeader | None:
        if event.type != "request/header":
            return state
        try:
            return RequestHeader.from_dict(event.payload)
        except ValueError as error:
            raise ProjectionError(f"请求头事件 seq {event.seq} 解码失败: {error}") from error

    def fold(self, events: Sequence[Event]) -> RequestHeader | None:
        """折全部事件里的最新请求头; 没有请求头事件时为 None。"""
        state = self.initial()
        for event in events:
            state = self.apply(state, event)
        return state


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionView:
    """一次折叠得到的会话视图。messages 与 busy 是实内容。"""

    messages: list[Message]
    # 最新一条请求头; 没有 request/header 事件时为 None。
    header: RequestHeader | None = None
    labels: dict[str, str] = field(default_factory=dict[str, str])
    usage: list[Usage] = field(default_factory=list[Usage])
    # 压缩事务未闭合时为 True; 消息仍是当前表面, 不因 start 丢失后续事件。
    busy: bool = False

    @classmethod
    def from_events(cls, events: Sequence[Event], *, leaf: str | None = None) -> Self:
        """从事件序列折叠出视图。不传 leaf 时取最后一个能还原成条目的事件。"""
        surface = SurfaceProjection()
        registry = ProjectionRegistry()
        registry.register(surface)
        states = registry.fold(events, leaf)
        state = cast(SurfaceState, states[surface.name])
        header = RequestHeaderProjection().fold(events)
        return cls(messages=surface.messages(state), header=header, busy=state.busy)


def _replace(state: SurfaceState, op: Replace, message: Message, event_id: str) -> SurfaceState:
    """用一条新消息影子替换 [start_seq, end_seq] 这一段表面。"""
    start_seq = op.start_seq
    end_seq = op.end_seq
    if start_seq > end_seq:
        raise ProjectionError(f"替换区间非法: start_seq {start_seq} > end_seq {end_seq}")
    covered = [
        entry
        for entry in state.entries
        if entry.start_seq <= end_seq and entry.end_seq >= start_seq
    ]
    _validate_coverage(covered, start_seq, end_seq, state.vacant)
    _validate_tool_pairs(state, start_seq, end_seq)
    kept = [
        entry for entry in state.entries if entry.end_seq < start_seq or entry.start_seq > end_seq
    ]
    replacement = SurfaceEntry(
        start_seq=start_seq,
        end_seq=end_seq,
        message=message,
        id=event_id,
        source_ids=_shadowed_ids(covered),
    )
    entries = sorted([*kept, replacement], key=lambda entry: entry.start_seq)
    return SurfaceState(entries=entries, busy=state.busy, vacant=state.vacant)


def _vacant(state: SurfaceState, event: Event) -> tuple[int, ...]:
    """log-only 事件占掉的 seq, 替换区间跨过它不算留洞。"""
    if event.seq is None:
        return state.vacant
    return (*state.vacant, event.seq)


def _shadowed_ids(covered: list[SurfaceEntry]) -> tuple[str, ...]:
    """被替换条目连同它此前吞下的 id, 换后仍能被 first_kept 定位到。"""
    ids: list[str] = []
    for entry in covered:
        for ident in (entry.id, *entry.source_ids):
            if ident and ident not in ids:
                ids.append(ident)
    return tuple(ids)


def _validate_coverage(
    covered: list[SurfaceEntry],
    start_seq: int,
    end_seq: int,
    vacant: tuple[int, ...],
) -> None:
    """区间必须由完整条目连续铺满; 只允许跨过已知的 log-only 事件 seq。"""
    if not covered:
        raise ProjectionError(f"替换区间 [{start_seq}, {end_seq}] 不在当前表面上")
    cursor = start_seq
    for entry in covered:
        if entry.start_seq < start_seq or entry.end_seq > end_seq:
            raise ProjectionError(
                f"替换区间 [{start_seq}, {end_seq}] 切开了条目 [{entry.start_seq}, {entry.end_seq}]"
            )
        if entry.start_seq != cursor:
            _require_vacant(cursor, entry.start_seq, vacant, start_seq, end_seq)
        cursor = entry.end_seq + 1
    if cursor != end_seq + 1:
        _require_vacant(cursor, end_seq + 1, vacant, start_seq, end_seq)


def _require_vacant(
    begin: int,
    end: int,
    vacant: tuple[int, ...],
    start_seq: int,
    end_seq: int,
) -> None:
    """[begin, end) 内每个 seq 都必须是 log-only 事件占掉的, 否则就是留洞。"""
    for seq in range(begin, end):
        if seq not in vacant:
            raise ProjectionError(f"替换区间 [{start_seq}, {end_seq}] 不完整, 在 seq {seq} 处断开")


def _validate_tool_pairs(state: SurfaceState, start_seq: int, end_seq: int) -> None:
    """toolCall 与配对的 tool/result 必须一起进区间或一起留在外面。"""
    calls: dict[str, SurfaceEntry] = {}
    results: dict[str, SurfaceEntry] = {}
    for entry in state.entries:
        message = entry.message
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolCall):
                    calls[block.id] = entry
        elif isinstance(message, ToolResultMessage):
            results[message.tool_call_id] = entry
    for call_id, call_entry in calls.items():
        result_entry = results.get(call_id)
        if result_entry is None:
            continue
        call_inside = start_seq <= call_entry.start_seq and call_entry.end_seq <= end_seq
        result_inside = start_seq <= result_entry.start_seq and result_entry.end_seq <= end_seq
        if call_inside != result_inside:
            raise ProjectionError(
                f"替换区间 [{start_seq}, {end_seq}] 拆开了工具调用 {call_id!r} 与它的结果"
            )


def _apply_context_edit(state: SurfaceState, event: Event) -> SurfaceState:
    """context/edit 按目标条目替换正文或删掉, 与旧 context() 回放一致。"""
    try:
        entry = event_to_entry(event)
    except ValueError as error:
        raise ProjectionError(
            f"事件 context/edit seq {event.seq} 无法解码, 判不出编辑目标: {error}"
        ) from error
    if not isinstance(entry, ContextEditEntry):
        raise ProjectionError(f"事件 context/edit seq {event.seq} 不是上下文编辑条目")
    vacant = _vacant(state, event)
    target = _entry_for_id(state.entries, entry.target_id)
    if target is None:
        return SurfaceState(entries=state.entries, busy=state.busy, vacant=vacant)
    try:
        message = _edited_message(target.message, entry)
    except SessionError as error:
        raise ProjectionError(str(error)) from error
    if message is None:
        entries = [item for item in state.entries if item is not target]
        holes = tuple(range(target.start_seq, target.end_seq + 1))
        return SurfaceState(entries=entries, busy=state.busy, vacant=(*vacant, *holes))
    entries = [replace(item, message=message) if item is target else item for item in state.entries]
    return SurfaceState(entries=entries, busy=state.busy, vacant=vacant)


def _compact_surface(state: SurfaceState, event: Event) -> SurfaceState:
    """把一个 compaction/summary 事件折进表面。

    旧区段 [表面首条, first_kept 前一条] 被一条摘要消息接管, first_kept 起的
    消息原样保留。落点若切开一条已合并的条目, 或把 toolCall 与它的结果分开,
    就回退到该条目的起点; 只回退, 不改写事件。压缩完成即清除 busy。
    """
    if event.seq is None:
        raise ProjectionError(f"压缩事件 {event.type} 缺少 seq, 无法投影")
    raw_summary = event.payload.get("summary")
    if not isinstance(raw_summary, str):
        raise ProjectionError(f"压缩事件 seq {event.seq} 缺少 summary 载荷")
    raw_first = event.payload.get("first_kept_entry_id")
    if not isinstance(raw_first, str):
        raise ProjectionError(f"压缩事件 seq {event.seq} 缺少 first_kept_entry_id 载荷")
    target = _entry_for_id(state.entries, raw_first)
    if target is None:
        raise ProjectionError(f"压缩事件 seq {event.seq} 指向了不存在的条目: {raw_first}")
    boundary = _retreat_boundary(state.entries, target.start_seq)
    dropped = [entry for entry in state.entries if entry.end_seq < boundary]
    # 旧区段里的 SystemMessage 都不进上下文; 压缩事件自带的检查点已经折成
    # 新的系统头部, 旧头部由它接管. 压缩事件之后追加的系统消息照常回放.
    kept = [
        entry
        for entry in state.entries
        if entry.start_seq >= boundary and not isinstance(entry.message, SystemMessage)
    ]
    prefix_start = dropped[0].start_seq if dropped else boundary
    prefix_end = boundary - 1 if dropped else boundary
    entries = _summary_entries(event, raw_summary, prefix_start, prefix_end)
    entries.extend(kept)
    return SurfaceState(entries=entries, busy=False, vacant=_vacant(state, event))


def _entry_for_id(entries: list[SurfaceEntry], entry_id: str) -> SurfaceEntry | None:
    for entry in entries:
        if entry.id == entry_id or entry_id in entry.source_ids:
            return entry
    return None


def _retreat_boundary(entries: list[SurfaceEntry], boundary: int) -> int:
    """落点不切开已合并条目, 也不拆开 toolCall 与它的 tool/result。"""
    while True:
        crossing = [entry for entry in entries if entry.start_seq < boundary <= entry.end_seq]
        if crossing:
            boundary = min(entry.start_seq for entry in crossing)
            continue
        first = next((entry for entry in entries if entry.start_seq == boundary), None)
        if first is not None and isinstance(first.message, ToolResultMessage):
            call_seq = _tool_call_seq_for(entries, first.message.tool_call_id)
            if call_seq is not None and call_seq < boundary:
                boundary = call_seq
                continue
        return boundary


def _tool_call_seq_for(entries: list[SurfaceEntry], tool_call_id: str) -> int | None:
    for entry in entries:
        message = entry.message
        if not isinstance(message, AssistantMessage):
            continue
        for block in message.content:
            if isinstance(block, ToolCall) and block.id == tool_call_id:
                return entry.start_seq
    return None


def _summary_entries(
    event: Event, summary: str, start_seq: int, end_seq: int
) -> list[SurfaceEntry]:
    """压缩检查点的系统消息在前, 摘要消息在后, 与旧 context() 回放顺序一致。"""
    entries: list[SurfaceEntry] = []
    system_message = _decode_compaction_system_message(event)
    if system_message is not None:
        entries.append(
            SurfaceEntry(
                start_seq=start_seq,
                end_seq=end_seq,
                message=system_message,
                id=f"{event.id}:system" if event.id else "",
            )
        )
    entries.append(
        SurfaceEntry(
            start_seq=start_seq,
            end_seq=end_seq,
            message=build_summary_message(summary),
            id=event.id,
        )
    )
    return entries


def _decode_compaction_system_message(event: Event) -> SystemMessage | None:
    raw = event.payload.get("system_message")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProjectionError(f"压缩事件 seq {event.seq} 的 system_message 载荷不是对象")
    try:
        return SystemMessage.from_dict(cast(dict[str, JsonValue], raw))
    except ValueError as error:
        raise ProjectionError(
            f"压缩事件 seq {event.seq} 的 system_message 解码失败: {error}"
        ) from error


def _decode_surface_message(event: Event) -> Message:
    raw = event.payload.get("message")
    if not isinstance(raw, dict):
        raise ProjectionError(f"事件 {event.type} seq {event.seq} 缺少 message 载荷")
    data = cast(dict[str, JsonValue], raw)
    try:
        match event.type:
            case "system/message":
                return SystemMessage.from_dict(data)
            case "user/message":
                return UserMessage.from_dict(data)
            case "assistant/message":
                return AssistantMessage.from_dict(data)
            case "tool/result":
                return ToolResultMessage.from_dict(data)
            case _:
                raise ProjectionError(f"未知 surface 事件类型: {event.type!r}")
    except ValueError as error:
        raise ProjectionError(
            f"事件 {event.type} seq {event.seq} 消息载荷解码失败: {error}"
        ) from error


def _branch_events(events: Sequence[Event], leaf: str | None) -> list[Event]:
    """从 leaf 沿 parent_id 回溯到根, 返回正序分支。"""
    by_id = {event.id: event for event in events}
    current = leaf if leaf is not None else _default_leaf(events)
    chain: list[Event] = []
    while current is not None:
        event = by_id.get(current)
        if event is None:
            raise ProjectionError(f"断链: 找不到事件 {current}")
        chain.append(event)
        current = event.parent_id
    chain.reverse()
    return chain


def _default_leaf(events: Sequence[Event]) -> str | None:
    """最后一个能还原成条目的事件。未知 type 不更新会话叶子。"""
    for event in reversed(events):
        try:
            entry = event_to_entry(event)
        except ValueError as error:
            raise ProjectionError(
                f"事件 {event.type} seq {event.seq} 无法解码, 判不出叶子: {error}"
            ) from error
        if entry is not None:
            return event.id
    return None


def _header_str(data: dict[str, JsonValue], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"字段 {key} 应为字符串")
    return value


def _header_optional_str(data: dict[str, JsonValue], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"字段 {key} 应为字符串或 null")
    return value


def _header_bool(data: dict[str, JsonValue], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"字段 {key} 应为布尔值")
    return value


def _header_int(data: dict[str, JsonValue], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"字段 {key} 应为整数")
    return value


def _header_optional_int(data: dict[str, JsonValue], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"字段 {key} 应为整数或 null")
    return value


def _header_optional_float(data: dict[str, JsonValue], key: str) -> float | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"字段 {key} 应为数字或 null")
    return float(value)


__all__ = (
    "AdapterDefaults",
    "HeaderReason",
    "Projection",
    "ProjectionError",
    "ProjectionRegistry",
    "RequestHeader",
    "RequestHeaderProjection",
    "SessionView",
    "SurfaceEntry",
    "SurfaceProjection",
    "SurfaceState",
)
