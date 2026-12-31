"""Web 会话业务面: Runtime 驱动, 命令与会话接口, 历史投影, 一轮对话.

每个工作区独立持有一个 WebApp: 同一事件循环调度各会话, 仅选中会话向网页转发事件.
HTTP 线程只调它的公开方法, 不直接碰 Runtime; SSE 连接从它的事件缓冲按 id 读.
ServeOptions 是 serve 子命令的输入; WebApp 的构造选项仍是关键字参数.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, cast
from uuid import uuid4

from agent.agents import AgentRegistryError
from agent.compaction import CompactionResult, user_turn
from agent.entry import (
    CustomEntry,
    MessageEntry,
    ModelChangeEntry,
    SessionEntry,
    ThinkingLevelChangeEntry,
)
from agent.extensions import QuickActionContext
from agent.general import GeneralAgent
from agent.lead import Delivery
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.projection import RequestHeader
from agent.runtime import Runtime
from agent.schedule import ScheduleTarget
from agent.session import (
    CompactionMark,
    ContextView,
    HistoryPage,
    JsonlBackend,
    SessionBackend,
    SessionError,
    SessionStore,
    StaleHistoryCursor,
    page_history,
    session_id_from_path,
)
from agent.skills import SkillCatalog
from agent.task_notify import watch_tasks
from agent.team import TeamBoardError
from agent.titles import normalize_title, title_from_entries
from agent.workspace_note import WorkspaceNotes
from ai.event import MessageEnd, ToolExecutionEnd
from ai.message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers import run_failure
from ai.providers.config import ProviderError, find_model, find_provider, load_providers
from ai.relay import RelayEncoder, tool_metrics
from ai.sse import DEFAULT_BUFFER_SIZE, EventBuffer, EventRelay, WireEvent
from ai.stream import RunIssue, StreamFn
from app.lead import LeadResult, LeadService, result_text

from ..changeset import (
    ChangeVersion,
    change_version,
    changeset_pr_prompt,
    current_records,
    is_fresh_record,
    latest_review_verdict,
    requirement_from,
)
from ..files import opener
from ..files.preferences import AppSelection, preferences
from ..files.reader import PreviewError, RawFile, containing_directory, read_raw, resolve_file
from ..files.service import FileSource, choices, locate
from ..im.agent_runtime import IM_DELIVERY_KIND, delivery_text
from ..pr import created_prs, is_main_branch
from ..repl import (
    _COMPACT_HELP,
    _STAMP_FORMAT,
    _STAMP_NAME,
    THINKING_LEVELS,
    ReplOptions,
    StreamFactory,
    _find_empty_session,
    _new_session_path,
    _run_extension_command,
    _session_is_empty,
    compact_text,
)
from ..reviewer import Stage, review_language, run_review, verify_records
from ..session_layout import SessionIndex
from ..settings import (
    DEFAULT_APPROVAL,
    OUTPUT_LANGUAGE_USAGE,
    WORKTREE_USAGE,
    ApprovalDefaults,
    approval_mode,
    approval_override,
    auto_review_choice,
    auto_review_config,
    auto_review_flag,
    auto_title_choice,
    auto_title_config,
    auto_title_flag,
    clear_session_approval,
    output_language_choice,
    output_language_config,
    output_language_mode,
    parse_auto_title_rounds,
    sandbox_choice,
    sandbox_flag,
    save_defaults,
    save_session_approval,
    session_approval,
    worktree_choice,
    worktree_config,
    worktree_mode,
)
from ..worktrees import (
    branch_status,
    cleanup_session_worktree,
    create_worktree,
    rollback_worktree,
)
from .attachments import Attachment, manifest, restore, store
from .formats import DEFAULT_FORMAT, WireFormat, create_format, format_names
from .inputs import FileUpload as FileUpload
from .inputs import WebRequestError as WebRequestError
from .inputs import chat_request
from .interactions import WebInteraction
from .models_config import catalog as models_catalog
from .models_config import save as save_models_config
from .review import review_pr, review_scope
from .stats import LeadStats, session_stats
from .system_open import open_with_system

HOST = "127.0.0.1"
DEFAULT_PORT = 8000
# 投递到事件循环线程的协程最多等这么久; 超时按 504 回给前端.
SUBMIT_TIMEOUT_SECONDS = 30.0
# 按钮触发的会话消息界面只显示按钮文字; 完整提示进会话文件可溯源.
MAX_DISPLAY_CHARS = 80
# 历史分页游标已被回退或重新编辑作废, 前端据此重新拉当前页而不是报错.
_CURSOR_GONE = "history_cursor_gone"


def send_item(text: str, display: str) -> dict[str, JsonValue]:
    """构造一条按钮触发的会话消息与它的界面标签."""
    label = display.strip()
    if (
        not text.strip()
        or not label
        or "\n" in label
        or "\r" in label
        or len(label) > MAX_DISPLAY_CHARS
    ):
        raise ValueError("send 消息需要完整 text 与单行短标签 display")
    return {"text": text, "display": label}


def require_display(raw: JsonValue) -> str | None:
    """校验会话接口的 display 标签; 给按钮触发的消息用."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise WebRequestError(400, "display 必须是字符串")
    label = raw.strip()
    if not label or "\n" in label or "\r" in label or len(label) > MAX_DISPLAY_CHARS:
        raise WebRequestError(400, f"display 必须是单行且不超过 {MAX_DISPLAY_CHARS} 字的按钮文字")
    return label


def validated_sends(answer: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """拒绝没有界面标签的 send, 防止把给模型的提示原样渲染给用户."""
    raw = answer.get("send")
    if raw is None:
        return answer
    if not isinstance(raw, list):
        raise ValueError("send 必须是数组")
    for item in cast("list[JsonValue]", raw):
        if not isinstance(item, dict) or set(item) != {"text", "display"}:
            raise ValueError("send 的每一项必须是 {text, display} 对象")
        text, display = item.get("text"), item.get("display")
        if not isinstance(text, str) or not isinstance(display, str):
            raise ValueError("send 的每一项必须有字符串 text 与 display")
        if item != send_item(text, display):
            raise ValueError("send 的每一项必须来自 send_item")
    return answer


type CommandKind = Literal["builtin", "extension", "skill"]

HELP_TEXT = (
    "命令:\n"
    "  /plan <目标>         只规划或调整任务树, 本轮不执行\n"
    f"  /compact            {_COMPACT_HELP}\n"
    "  /reload             重新加载扩展、技能与命令\n"
    "  /help               显示这段帮助\n"
    "  /settings           打开设置面板; 改 provider/model/thinking/approval/sandbox/\n"
    "                      auto_title/worktree/output_language/auto_review\n"
    "  /commands           列出内置命令, 扩展命令与技能\n"
    "  /cmd <名字> [参数]  执行一条扩展命令\n"
    "  /<技能名> [要求]    可在消息中途插入技能, 保留完整原文\n"
    "  /skill:<技能名> [要求]\n"
    "                      同上; 未知技能名会报错\n"
    "运行中可以切换会话。模型和思考档位变更从下一次请求生效。\n"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandEntry:
    """斜杠菜单的一行. kind 决定前端怎么补全与调用."""

    name: str
    description: str
    kind: CommandKind
    argument_hint: str = ""

    def to_dict(self) -> dict[str, JsonValue]:
        row: dict[str, JsonValue] = {
            "name": self.name,
            "description": self.description,
            "kind": self.kind,
        }
        if self.argument_hint:
            row["argument_hint"] = self.argument_hint
        return row


BUILTIN_COMMANDS: tuple[CommandEntry, ...] = (
    CommandEntry(name="/compact", description=_COMPACT_HELP, kind="builtin"),
    CommandEntry(name="/reload", description="重新加载扩展、技能与命令", kind="builtin"),
    CommandEntry(name="/help", description="显示帮助", kind="builtin"),
    CommandEntry(
        name="/settings",
        description="查看或改 provider/model/thinking/approval/sandbox",
        kind="builtin",
    ),
    CommandEntry(name="/commands", description="列出命令与技能", kind="builtin"),
    CommandEntry(name="/quit", description="结束会话 (关闭页面)", kind="builtin"),
)

_CHAT_COMMANDS = frozenset(entry.name for entry in BUILTIN_COMMANDS) | {"/cmd", "/plan"}


@dataclass(frozen=True, slots=True, kw_only=True)
class ServeOptions:
    """一次 Web 外壳的全部输入. 会话与工具开关与 ReplOptions 同义."""

    provider: str
    model: str
    # 领域 agent: 内置名 (default) 或外部声明路径.
    agent: str | AgentProfile = "default"
    workspace_profile: Callable[[str], AgentProfile] | None = None
    host: str = HOST
    port: int = DEFAULT_PORT
    session_path: str | None = None
    continue_latest: bool = False
    new_session: bool = False
    cwd: str = "."
    system: str = ""
    thinking: str | None = None
    session_backend: SessionBackend = field(default_factory=JsonlBackend)
    approval: ApprovalMode = DEFAULT_APPROVAL
    sandbox: bool = False
    approval_locked: bool = False
    extensions: tuple[str, ...] = ()
    # 已加载的技能目录, 技能根目录序列, 或 None 表示按默认根发现.
    skills: SkillCatalog | Sequence[str | Path] | None = None
    timeout: float = 60.0
    format_name: str = DEFAULT_FORMAT
    relay: EventRelay | None = None

    def repl_options(self) -> ReplOptions:
        return ReplOptions(
            agent=self.agent,
            provider=self.provider,
            model=self.model,
            session_path=self.session_path,
            continue_latest=self.continue_latest,
            new_session=self.new_session,
            cwd=self.cwd,
            system=self.system,
            thinking=self.thinking,
            approval=self.approval,
            sandbox=self.sandbox,
            session_backend=self.session_backend,
            extensions=self.extensions,
            skills=self.skills,
            timeout=self.timeout,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionSwitch:
    """切换会话时交给装配器的输入: 目标文件与目标会话的设置.

    skills 传当前已加载的目录, 让新 Runtime 原样复用; None 表示按原始选项或默认根重新发现.
    """

    path: str
    provider: str
    model: str
    thinking: str | None
    skills: SkillCatalog | None
    approval: ApprovalMode = DEFAULT_APPROVAL
    sandbox: bool = False
    interaction: WebInteraction = field(default_factory=WebInteraction)
    store: SessionStore | None = None
    approval_override: ApprovalMode | None = None


def _session_model(store: SessionStore, origin: _Session) -> tuple[str, str, str | None]:
    # 显式选择可能比最后一次请求更新。没改过的设置则从普通请求恢复, 不用收尾模型。
    route = store.last_model()
    thinking = store.last_thinking_level()
    if route is None or thinking is None:
        for event in reversed(store.events()):
            if event.type == "request/header" and event.payload.get("phase") not in (
                "alignment",
                "final_answer",
                "final_rewrite",
            ):
                header = RequestHeader.from_dict(event.payload)
                route = route or (header.provider, header.model)
                thinking = thinking or header.thinking_level
                break
    # 早期会话和从回复创建的分支可能没有请求头。
    if route is None:
        for entry in reversed(store.branch()):
            if isinstance(entry, MessageEntry) and isinstance(entry.message, AssistantMessage):
                route = entry.message.provider, entry.message.model
                break
    provider, model = route or (origin.provider, origin.model)
    return provider, model, thinking or origin.runtime.thinking_level


# 按 (provider, model, thinking, skills, path) 重建一个 Runtime; 由 run_web 提供.
type SessionBuilder = Callable[[SessionSwitch], Runtime]


class BackgroundServices(Protocol):
    """WebApp 后台循环托管的长期服务 (定时任务与 IM)."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


_SESSION_SUFFIX = ".jsonl"
_LEAD_PAGE_SIZE = 30


def _session_title(raw: JsonValue) -> str:
    """会话标题只存在会话内容里, 不再拿去当文件名."""
    if not isinstance(raw, str):
        raise WebRequestError(400, "name 必须是字符串")
    title = normalize_title(raw)
    if not title:
        raise WebRequestError(400, "名字不能为空")
    return title


def _last_user_at(entries: Sequence[SessionEntry]) -> float | None:
    """最后一条用户消息的写入时刻; 设置通知与各类机器记录都不算用户活动."""
    latest: float | None = None
    for entry in entries:
        if not isinstance(entry, MessageEntry):
            continue
        message = entry.message
        if not isinstance(message, UserMessage) or message.settings_notice or message.lead_mail:
            continue
        try:
            stamp = datetime.fromisoformat(entry.at).timestamp()
        except ValueError:
            continue
        if latest is None or stamp > latest:
            latest = stamp
    return latest


def _session_fields(path: Path, backend: SessionBackend) -> dict[str, JsonValue]:
    """同一次读取派生列表字段: 内容里的显式标题优先, 旧文件名标题只作兜底。"""
    fields: dict[str, JsonValue] = {
        "id": session_id_from_path(path),
        "title": None if _STAMP_NAME.fullmatch(path.name) else path.stem,
        "empty": False,
    }
    store = SessionStore(path, cwd=str(path.parent), backend=backend)
    try:
        entries = store.entries()
    except (OSError, SessionError, ValueError):
        return fields
    if fields["id"] is None and store.header:
        fields["id"] = store.header.id
    if (title := title_from_entries(entries)) and (
        title.source == "info" or fields["title"] is None
    ):
        fields["title"] = title.text
    elif title and path.name.startswith("lead-"):
        fields["title"] = title.text.partition(": ")[2] or title.text
    fields["empty"] = store.is_empty()
    fields["last_user_at"] = _last_user_at(entries)
    if prs := created_prs(entries):
        fields["prs"] = [{"url": url, "followups": turns} for url, turns in prs]
    if (verdict := latest_review_verdict(entries)) is not None:
        fields["review_verdict"] = verdict
    return fields


_T = TypeVar("_T")


def _joined_text(content: Sequence[TextContent | ImageContent | ThinkingContent | ToolCall]) -> str:
    """一条消息里所有文本块拼起来; 图片, 思考与工具调用不进 text 字段."""
    return "".join(block.text for block in content if isinstance(block, TextContent))


def _tool_calls(message: AssistantMessage) -> list[JsonValue]:
    """助手消息里的工具调用, 只留前端画状态行需要的三个字段."""
    calls: list[JsonValue] = []
    for block in message.content:
        if isinstance(block, ToolCall):
            calls.append({"id": block.id, "name": block.name, "arguments": block.arguments})
    return calls


def _history_message(
    message: Message, attachments: dict[str, Attachment] | None = None
) -> dict[str, JsonValue] | None:
    """一条投影消息转成线形状. 系统消息不进历史, 返回 None."""
    match message:
        case UserMessage():
            if message.settings_notice:
                return None
            if message.lead_mail:
                return {
                    "role": "user",
                    "lead_mail": message.lead_mail,
                    "text": "",
                    "timestamp": message.timestamp,
                }
            text = (
                message.content
                if isinstance(message.content, str)
                else _joined_text(message.content)
            )
            row: dict[str, JsonValue] = {
                "role": "user",
                "text": message.source_text or text,
                "timestamp": message.timestamp,
            }
            if (
                attachments is not None
                and message.source_text is not None
                and isinstance(message.content, list)
                and text.endswith("</attachments>")
            ):
                files = restore(attachments_dir(), text, message.source_text)
                if files:
                    attachments.update((item.id, item) for item in files)
                    row["files"] = [item.wire() for item in files]
                    row["text"] = message.source_text
            # 没有图的旧行保持原形状, 前端按缺省空列表处理.
            images: list[JsonValue] = (
                []
                if isinstance(message.content, str)
                else [
                    {"mime_type": block.mime_type, "data": block.data}
                    for block in message.content
                    if isinstance(block, ImageContent)
                ]
            )
            if images:
                row["images"] = images
            return row
        case AssistantMessage():
            return {
                "role": "assistant",
                "text": _joined_text(message.content),
                "thinking": "".join(
                    block.thinking
                    for block in message.content
                    if isinstance(block, ThinkingContent)
                ),
                "tool_calls": _tool_calls(message),
                **({"alignment": True} if message.alignment else {}),
                **({"stopped": True} if message.stop_reason == "aborted" else {}),
                **({"failed": True} if message.stop_reason == "error" else {}),
                **({"issue": message.issue.to_dict()} if message.issue else {}),
                **(
                    {"error": message.error_message[:300]}
                    if message.stop_reason == "error"
                    and message.error_message
                    and not message.issue
                    else {}
                ),
                "timestamp": message.timestamp,
            }
        case ToolResultMessage():
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "name": message.tool_name,
                **tool_metrics(message),
                "text": ""
                if message.tool_name in ("skill", "lead_read_report") and not message.is_error
                else _joined_text(message.content),
                "is_error": message.is_error,
                "timestamp": message.timestamp,
            }
        case SystemMessage():
            return None


def _compaction_row(mark: CompactionMark) -> dict[str, JsonValue]:
    return {
        "role": "compaction",
        "entry_id": mark.id,
        "text": mark.summary,
        "tokens_before": mark.tokens_before,
        "tokens_after": mark.tokens_after,
        "folded": mark.folded,
        "timestamp": 0,
    }


def _history_messages(
    messages: Sequence[Message],
    legacy_source: Callable[[str], str] | None = None,
    *,
    entry_ids: Sequence[str | None] = (),
    attachments: dict[str, Attachment] | None = None,
    include_skills: bool = False,
    marks: Sequence[CompactionMark] = (),
) -> list[JsonValue]:
    """投影消息序列转成按原顺序排列的线形状, 跳过系统消息."""
    rows: list[JsonValue] = []
    ordered = sorted(marks, key=lambda mark: mark.before)
    mark_index = 0

    def flush_marks(index: int) -> None:
        nonlocal mark_index
        while mark_index < len(ordered) and ordered[mark_index].before <= index:
            rows.append(_compaction_row(ordered[mark_index]))
            mark_index += 1

    for index, message in enumerate(messages):
        flush_marks(index)
        row = _history_message(message, attachments)
        if row is not None:
            if entry_ids and isinstance(message, (UserMessage, AssistantMessage)):
                row["entry_id"] = entry_ids[index]
            if legacy_source and isinstance(message, UserMessage) and message.source_text is None:
                text = row["text"]
                if isinstance(text, str) and "\n\n" in text:
                    row["text"] = legacy_source(text)
            if include_skills:
                if isinstance(message, ToolResultMessage) and message.tool_name == "skill":
                    row["text"] = _joined_text(message.content)
                elif isinstance(message, UserMessage) and isinstance(source := row["text"], str):
                    content = message.content
                    body = content if isinstance(content, str) else _joined_text(content)
                    if source and body != source and _SKILL_REFERENCE.search(source):
                        prefix, sep, tail = body.rpartition("\n\n" + source)
                        if sep and prefix and (not tail or tail.startswith("\n\n<attachments>")):
                            row["skill_body"] = prefix
            rows.append(row)
    flush_marks(len(messages))
    while mark_index < len(ordered):
        rows.append(_compaction_row(ordered[mark_index]))
        mark_index += 1
    return rows


def _history_nav(
    messages: Sequence[Message],
    entry_ids: Sequence[str | None],
    legacy_source: Callable[[str], str] | None = None,
) -> list[JsonValue]:
    """完整会话的用户消息索引, 供前端在不加载全部页时也能展示全量导航."""
    nav: list[JsonValue] = []
    for index, message in enumerate(messages):
        if not isinstance(message, UserMessage) or message.settings_notice or message.lead_mail:
            continue
        entry_id = entry_ids[index] if index < len(entry_ids) else None
        if not isinstance(entry_id, str):
            continue
        text = message.source_text or (
            message.content if isinstance(message.content, str) else _joined_text(message.content)
        )
        if legacy_source and message.source_text is None and "\n\n" in text:
            text = legacy_source(text)
        nav.append({"entry_id": entry_id, "text": text[:240]})
    return nav


def _queued_inputs(runtime: Runtime) -> Iterator[tuple[str, UserMessage]]:
    pending = runtime.pending
    for mode, queue in (("steer", pending.steering), ("follow_up", pending.follow_up)):
        for item in queue:
            if isinstance(item, UserMessage) and item.queue_id:
                yield mode, item


def _queued_images(item: UserMessage) -> list[ImageContent]:
    if isinstance(item.content, str):
        return []
    return [block for block in item.content if isinstance(block, ImageContent)]


def _queued_draft(item: UserMessage, mode: str | None = None) -> dict[str, JsonValue]:
    row: dict[str, JsonValue] = {"id": item.queue_id, "text": item.original_text}
    images = _queued_images(item)
    if mode is not None:
        row["mode"] = mode
        if images:
            row["image_count"] = len(images)
    elif images:
        row["images"] = [{"mime_type": image.mime_type, "data": image.data} for image in images]
    return row


def _model_image_input(provider: str, model: str) -> bool | None:
    """供应商表里该模型的输入模态是否含图片. 未登记时返回 None (无法确认)."""
    try:
        return find_model(find_provider(provider), model).supports_image
    except ProviderError:
        return None


# 技能名不能吞掉后续要求, 也不匹配 URL、分数和路径中的片段。
# 中文可以紧接技能, 英文单词间仍以空白分隔。
_SKILL_BOUNDARY = r"\s\u3400-\u9fff、。，！？；："  # noqa: RUF001
_SKILL_REFERENCE = re.compile(
    rf"(?:(?:^|(?<=[{_SKILL_BOUNDARY}\uff08]))/(?P<explicit>skill:)?|^(?P<legacy>skill:))"
    rf"(?P<name>[a-z0-9]+(?:-[a-z0-9]+)*)?(?=$|[{_SKILL_BOUNDARY}\uff09])"
)


def attachments_dir() -> Path:
    """附件落盘目录, 会话历史里的附件路径从这里可读."""
    return Path.home() / ".tao" / "attachments"


@dataclass(slots=True)
class _Run:
    start: int
    interactive: bool
    stopping: asyncio.Event | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    end: int | None = None
    error: str = ""
    cancelled: bool = False


class _SessionEvents(EventBuffer):
    foreground: EventRelay | None = None

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.phase = ""
        self.phase_start = self.last_data = 0.0
        self.generating: dict[int, JsonValue] = {}
        self.issue: dict[str, JsonValue] | None = None

    def model_activity(self) -> dict[str, JsonValue]:
        now = time.monotonic()
        return {
            "kind": self.phase,
            "elapsed_ms": int((now - self.phase_start) * 1000),
            "idle_ms": int((now - self.last_data) * 1000) if self.last_data else None,
            "calls": list(self.generating.values()),
        }

    def publish(self, event: WireEvent) -> WireEvent:
        data = event.data
        phase = self.phase
        if event.type == "run_issue":
            self.issue = data if data.get("phase") == "retrying" else None
        elif event.type == "message_reset" or (
            event.type == "message_start" and data.get("role") == "assistant"
        ):
            phase = "waiting"
        elif event.type == "message_update" and (data.get("delta") or data.get("thinking")):
            phase = "answer" if data.get("delta") else "thinking"
            self.last_data = time.monotonic()
        elif event.type == "tool_args_progress":
            phase = "args"
            self.last_data = time.monotonic()
            index = data["index"]
            if isinstance(index, int):
                self.generating[index] = data
        elif event.type in {"agent_start", "message_end", "agent_end", "run_error"}:
            phase = ""
            self.last_data = 0.0
            self.generating.clear()
        if phase != "waiting":
            self.issue = None
        if phase != self.phase:
            self.phase = phase
            self.phase_start = time.monotonic()
        # 客户端回放只用 tool_update 推进游标, 不保留每次刷新的输出尾部。SSE 仍收原事件。
        replay = replace(event, data={}) if event.type == "tool_update" else event
        assigned = super().publish(replay)
        if self.foreground is not None:
            self.foreground.publish(event)
        return assigned if replay is event else replace(event, id=assigned.id)


@dataclass(slots=True)
class _Session:
    runtime: Runtime
    path: str | None
    provider: str
    model: str
    interaction: WebInteraction
    events: _SessionEvents
    client_id: str = field(init=False)
    unselected: bool = False  # 与可聊天的纯内存会话区分, 两者都没有文件路径。
    attachments: dict[str, Attachment] = field(default_factory=dict[str, Attachment])
    recent_files: deque[str] = field(default_factory=lambda: deque[str](maxlen=256))
    history_snapshot: tuple[str, ContextView] | None = None
    stats_snapshot: tuple[str, dict[str, JsonValue]] | None = None
    latest: _Run | None = None
    turn: asyncio.Task[None] | None = None
    approval_override: ApprovalMode | None = None
    pending_approval: ApprovalMode | None = None
    pending_sandbox: bool | None = None
    approval_waiter: asyncio.Task[None] | None = None
    sandbox_waiter: asyncio.Task[None] | None = None
    review_run: dict[str, JsonValue] | None = None
    review_task: asyncio.Task[None] | None = None
    compact_task: asyncio.Task[None] | None = None
    idle_since: float | None = None
    compact_seq: int = 0
    compact_result: str = ""

    def __post_init__(self) -> None:
        self.client_id = (
            self.runtime.session_id or session_id_from_path(self.path or "") or uuid4().hex
        )

    @property
    def busy(self) -> bool:
        return (
            self.pending_approval is not None or self.pending_sandbox is not None or self.executing
        )

    @property
    def executing(self) -> bool:
        return (
            self.turn is not None
            or self.runtime.compacting
            or self.compact_task is not None
            or (
                isinstance(self.runtime, GeneralAgent)
                and bool(self.runtime.subagent_manager.running or self.runtime.jobs.running)
            )
        )

    def can_sleep(self) -> bool:
        runtime = self.runtime
        if (
            self.busy
            or self.pending()
            or (self.review_task and not self.review_task.done())
            or runtime.is_streaming
            or runtime.pending.steering
            or runtime.pending.follow_up
            or runtime.pending_tool_calls
            or not runtime.session
            or not runtime.session.header
        ):
            return False
        if isinstance(runtime, GeneralAgent):
            board = runtime.team_board
            board.refresh()
            if board.queued or any(t.status in ("pending", "in_progress") for t in board.list()):
                return False
        return True

    def stats(self) -> dict[str, JsonValue]:
        # 用量取自原始分支而非可见历史。模型切换也可能改变窗口大小。
        leaf = self.runtime.projection_leaf
        window = self.runtime.context_window
        if self.stats_snapshot is not None:
            previous, stats = self.stats_snapshot
            if previous == leaf and stats["context_window"] == window:
                return stats.copy()
        stats = session_stats(self.runtime.branch_messages(), window)
        self.stats_snapshot = (leaf, stats) if leaf is not None else None
        return stats.copy()

    def paged_history(self) -> ContextView:
        # 只在事件循环内复用同一叶子的投影。追加、编辑和隐藏都会产生新叶子。
        leaf = self.runtime.projection_leaf
        if self.history_snapshot is not None and self.history_snapshot[0] == leaf:
            return self.history_snapshot[1]
        view = self.runtime.history()
        self.history_snapshot = (leaf, view) if leaf is not None else None
        return view

    def restore_file_history(self, messages: Sequence[Message]) -> None:
        successful: set[str] = set()
        for message in reversed(messages):
            if len(self.recent_files) == self.recent_files.maxlen:
                break
            if isinstance(message, ToolResultMessage) and not message.is_error:
                successful.add(message.tool_call_id)
            if not isinstance(message, AssistantMessage):
                continue
            for call in reversed(message.content):
                if not isinstance(call, ToolCall) or call.id not in successful:
                    continue
                raw = call.arguments.get("path")
                if not isinstance(raw, str) or call.name not in {"read", "write", "edit"}:
                    continue
                if (
                    call.name == "write"
                    and call.arguments.get("temporary") is True
                    and Path(raw).parts[:1] != ("temp",)
                ):
                    raw = str(Path("temp") / raw)
                if raw not in self.recent_files:
                    self.recent_files.append(raw)
                    if len(self.recent_files) == self.recent_files.maxlen:
                        break

    def pending(self) -> dict[str, JsonValue] | None:
        pending = self.interaction.pending
        return pending.payload() if pending and not pending.answer.done() else None

    def compact_result_payload(self) -> dict[str, JsonValue] | None:
        if not self.compact_seq:
            return None
        return {"id": self.compact_seq, "text": self.compact_result}


class WebApp:
    """一个工作区的前台会话、后台任务、事件循环与网页事件流。

    事件循环线程是 Runtime 的唯一驱动者. HTTP 线程通过 _submit 投递协程并
    等结果, 通过 EventBuffer 按 id 读事件; 两边不共享可变的运行状态.
    """

    def __init__(
        self,
        runtime: Runtime,
        *,
        provider: str,
        model: str,
        stream_factory: StreamFactory | None = None,
        format_name: str = DEFAULT_FORMAT,
        static_dir: Path | None = None,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        relay: EventRelay | None = None,
        cwd: str = ".",
        session_path: str | None = None,
        session_builder: SessionBuilder | None = None,
        approval_locked: bool = False,
        approval_defaults: ApprovalDefaults | None = None,
        session_approval_override: ApprovalMode | None = None,
        sandbox: bool = False,
        session_backend: SessionBackend | None = None,
        services: BackgroundServices | None = None,
        interaction: WebInteraction | None = None,
        sessions_root: Path | None = None,
    ) -> None:
        self.workspace_builder: Callable[[Path], WebApp] | None = None
        self.on_global_approval_change: Callable[[WebApp], None] | None = None
        self.cwd = cwd
        self.session_backend = session_backend or JsonlBackend()
        self._session_index = SessionIndex(self.session_backend)
        self.sessions_root = sessions_root or self.session_backend.directory
        self.events: EventRelay = relay if relay is not None else EventBuffer(buffer_size)
        self._buffer_size = buffer_size
        self._background: dict[Path, _Session] = {}
        self._sleeping: dict[Path, tuple[str, str, str | None]] = {}
        self._idle_task: asyncio.Task[None] | None = None
        self._idle_seconds = 15 * 60.0
        with contextlib.suppress(ValueError):
            minutes = float(os.getenv("TAO_SESSION_IDLE_MINUTES", "15"))
            if math.isfinite(minutes) and minutes > 0:
                self._idle_seconds = max(0.05, minutes * 60)
        self._completed: deque[tuple[str, _Run, _SessionEvents]] = deque(maxlen=8)
        self._active = _Session(
            runtime,
            session_path,
            provider,
            model,
            interaction or WebInteraction(),
            _SessionEvents(buffer_size),
        )
        self._active.approval_override = session_approval_override
        self._active.events.foreground = self.events
        self._bind(self._active)
        self._encoder = RelayEncoder()
        self.static_dir = (
            static_dir if static_dir is not None else Path(__file__).parent.parent / "static"
        )
        self.default_format = create_format(format_name)
        self._factory = stream_factory
        self._session_builder = session_builder
        self._approvals = approval_defaults or ApprovalDefaults(runtime.approval_mode)
        self._approval_locked = approval_locked or session_builder is None
        self._sandbox = sandbox
        self._default_sandbox = sandbox
        enabled, rounds = auto_title_config()
        self._auto_title = enabled
        self._default_auto_title = enabled
        self._auto_title_rounds = rounds
        self._output_language = output_language_config()
        self._default_output_language = self._output_language
        self._worktree = worktree_config()
        self._auto_review = auto_review_config()
        self._file_apps = AppSelection()
        runtime.set_auto_title_rounds(rounds if enabled else None)
        self._services = services
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._switching = False
        self._closed = False
        self._session_cache: dict[Path, tuple[float, int, dict[str, JsonValue]]] = {}
        self._stop_tasks: Callable[[], None] = lambda: None
        self._task_refresh: asyncio.TimerHandle | None = None
        self._pending_role: dict[Path, str] = {}
        self._lead_stats = LeadStats(self.session_backend)
        self._lead = LeadService(
            self.session_backend, self._deliver_lead, busy=self._busy_path, changed=self._on_lead
        )
        self._start_loop()
        if self._loop and self._session_builder:
            self._loop.call_soon_threadsafe(self._lead.start)
        self._watch_tasks()
        if services is not None and self._loop is not None:
            asyncio.run_coroutine_threadsafe(services.start(), self._loop).result(timeout=5.0)

    @property
    def runtime(self) -> Runtime:
        return self._active.runtime

    @property
    def session_path(self) -> str | None:
        return self._active.path

    @property
    def provider(self) -> str:
        return self._active.provider

    @property
    def model(self) -> str:
        return self._active.model

    @property
    def running(self) -> bool:
        return self._active.turn is not None

    def _bind(self, session: _Session) -> None:
        session.history_snapshot = None
        session.stats_snapshot = None
        if isinstance(session.runtime, GeneralAgent):
            session.runtime.relay = session.events

    def _watch_tasks(self) -> None:
        self._stop_tasks()
        loop, path = self._loop, self._session_file()
        if path is None or loop is None or not isinstance(self.runtime, GeneralAgent):
            return

        def changed() -> None:
            if not self._closed:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._schedule_task_refresh)

        self._stop_tasks = watch_tasks(self.session_backend, path, changed)
        changed()

    def _schedule_task_refresh(self) -> None:
        if self._task_refresh is None and not self._closed:
            self._task_refresh = asyncio.get_running_loop().call_later(0.04, self._refresh_tasks)

    def _refresh_tasks(self) -> None:
        self._task_refresh = None
        if not self._closed and isinstance(self.runtime, GeneralAgent):
            try:
                self.runtime.team_board.refresh()
            except (OSError, ValueError, SessionError, TeamBoardError) as error:
                logging.getLogger(__name__).warning("同步任务板失败: %s", error)

    def _start_loop(self) -> None:
        """起后台事件循环线程. 循环就绪后才返回, 调用方可以直接投递协程."""
        ready = threading.Event()

        def serve() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            ready.set()
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

        self._thread = threading.Thread(target=serve, name="tao-web", daemon=True)
        self._thread.start()
        ready.wait()

    def close(self) -> None:
        """停事件循环线程并关闭事件缓冲. 可重复调用."""
        if self._closed:
            return
        self._closed = True
        self._stop_tasks()
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            self.events.close()
            return
        if loop.is_running():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._close_sessions(), loop).result(timeout=5.0)
        self.events.close()
        services = self._services
        self._services = None
        if services is not None and loop.is_running():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(services.stop(), loop).result(timeout=5.0)

        # 循环已经停了时这里会报 RuntimeError, 线程剩下的只是退出.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5.0)
        self._loop = None
        self._thread = None

    async def _close_sessions(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
            await asyncio.gather(self._idle_task, return_exceptions=True)
        await self._lead.stop()
        for session in (self._active, *self._background.values()):
            session.events.foreground = None
            session.interaction.stop()
            if session.runtime.compacting:
                await session.runtime.abort()
            if session.compact_task:
                session.compact_task.cancel()
                await asyncio.gather(session.compact_task, return_exceptions=True)
            if session.turn:
                session.turn.cancel()
                await asyncio.gather(session.turn, return_exceptions=True)
            await self._retire(session)

    async def _close_runtime(self, runtime: Runtime) -> None:
        if isinstance(runtime, GeneralAgent):
            await runtime.close()

    async def _retire(self, session: _Session) -> None:
        task = session.review_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        session.review_task = None
        await self._close_runtime(session.runtime)
        session.events.close()

    def _submit(
        self, coroutine: Coroutine[object, object, _T], *, timeout: float | None = None
    ) -> _T:
        """把协程投到事件循环线程并等结果. 关闭或超时报明确的 HTTP 错误."""
        loop = self._loop
        if loop is None or not loop.is_running():
            coroutine.close()
            raise WebRequestError(503, "Web 服务已停止")
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, loop).result(
                timeout=timeout or SUBMIT_TIMEOUT_SECONDS
            )
        except TimeoutError as error:
            raise WebRequestError(504, "事件循环等待超时") from error

    @property
    def _sessions_dir(self) -> Path:
        return self.session_backend.directory

    def _session_fields_at(self, path: Path, mtime: float, size: int) -> dict[str, JsonValue]:
        """按 (路径, 修改时间, 字节数) 缓存会话概览字段, 切换会话时不重复读整份记录."""
        cached = self._session_cache.get(path)
        if cached is not None and cached[0] == mtime and cached[1] == size:
            return dict(cached[2])
        fields = _session_fields(path, self.session_backend)
        self._session_cache[path] = (mtime, size, fields)
        return dict(fields)

    def sessions(self, *, archived: bool = False) -> dict[str, JsonValue]:
        """按归档状态列出会话, 用户最后开口的在前。

        排序只跟随用户消息, 不看文件修改时间: 后台会话的请求头、工具记录与
        变更评审都会写文件, 按 mtime 排会让列表在浏览时来回跳。
        """
        current_path = self._session_file()
        current = str(current_path) if current_path is not None else None
        files = self._session_index.primary(archived=archived)
        rows: list[JsonValue] = []
        if (
            not archived
            and current_path is not None
            and all(path != current_path for _, _, path, _ in files)
            and not self.session_backend.is_archived(current_path)
        ):
            # 新会话尚未写入第一行时磁盘上还没有文件, 但当前会话仍应出现在列表里.
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            rows.append(
                {
                    "path": current,
                    "name": current_path.name,
                    "id": session_id_from_path(current_path),
                    "title": None,
                    "updated_at": stamp,
                    "bytes": 0,
                    "empty": True,
                    "current": True,
                }
            )
        ordered: list[tuple[tuple[float, str], dict[str, JsonValue]]] = []
        for mtime, name, path, size in files:
            fields = self._session_fields_at(path, mtime, size)
            last_user = fields.pop("last_user_at", None)
            at = float(last_user) if isinstance(last_user, (int, float)) else mtime
            ordered.append(
                (
                    (at, name),
                    {
                        "path": str(path),
                        "name": name,
                        **fields,
                        "updated_at": datetime.fromtimestamp(at)
                        .astimezone()
                        .isoformat(timespec="seconds"),
                        "bytes": size,
                        "current": current_path is not None and path == current_path,
                    },
                )
            )
        ordered.sort(key=lambda item: item[0], reverse=True)
        rows.extend(row for _key, row in ordered)
        visible = {
            sid: str(row["path"])
            for row in rows
            if isinstance(row, dict) and isinstance(sid := row.get("id"), str)
        }
        leader, parents = self._lead.store.session_tree(visible)
        for row in rows:
            if not isinstance(row, dict):
                continue
            path = Path(str(row["path"]))
            if leader and row.get("id") == leader:
                row["leader"] = True
                row["empty"] = False
            elif parent := parents.get(str(row.get("id"))):
                row["lead_parent_id"] = parent
            session = self._active if row["current"] else self._background.get(path)
            if path in self._sleeping:
                row["sleeping"] = True
            if session and session.busy:
                row["running"] = True
                if session.pending():
                    row["waiting"] = True
        rows.sort(key=lambda r: not (isinstance(r, dict) and r.get("leader")))
        return {"current": current, "sessions": rows}

    def _is_leader(self) -> bool:
        return bool(
            self.runtime.session_id and self.runtime.session_id == self._lead.store.leader_id
        )

    def _on_lead(self) -> None:
        current = self.runtime.session
        if current and not self._active.busy and self.session_backend.exists(current.path):
            leaf = self.runtime.projection_leaf
            current.refresh()
            if leaf != self.runtime.projection_leaf:
                self._active.history_snapshot = None
                self._publish(WireEvent(type="history_changed", data={}))
        self._publish(WireEvent(type="lead", data={}))
        self._publish(WireEvent(type="sessions_updated", data={}))

    def lead_events(self, before: str | None, category: str) -> dict[str, JsonValue]:
        if category not in ("all", "reports", "errors"):
            raise WebRequestError(400, "无效的消息筛选")
        try:
            cursor = int(before or "")
        except ValueError as error:
            raise WebRequestError(400, "无效的消息游标") from error
        if not 0 < cursor < 2**63:
            raise WebRequestError(400, "无效的消息游标")
        return self._lead.store.event_page(cursor, category, _LEAD_PAGE_SIZE)

    def lead_status(self) -> dict[str, JsonValue]:
        state = self._lead.store.snapshot(event_limit=_LEAD_PAGE_SIZE, notices=True)
        revision = state["revision"]
        if state["leader_id"] and isinstance(revision, int):
            self._lead_stats.populate(state, self._lead.store.execution_periods(revision))
        tasks = state["tasks"]
        if isinstance(tasks, list):
            for item in tasks:
                if isinstance(item, dict):
                    item.pop("title", None)
        runtime = self.runtime
        state["available"] = isinstance(runtime, GeneralAgent) and runtime.lead_available
        if (
            isinstance(runtime, GeneralAgent)
            and state["leader_id"]
            and state["leader_id"] == runtime.session_id
            and runtime.workspace_notes_enabled
        ):
            state["note"] = WorkspaceNotes(self._sessions_dir).summary()
        for path, action in self._pending_role.copy().items():
            state.update(pending_path=str(path), pending_action=action)
        return state

    def lead_command(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        async def change() -> dict[str, JsonValue]:
            return self._change_lead(payload)

        return self._submit(change())

    def _change_lead(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        action = payload.get("action")
        path = self._session_path_from(payload)
        if path.parent != self._sessions_dir or action not in (
            "decide",
            "read_task",
            "read_report",
            "promote",
            "demote",
            "assign",
            "cancel",
            "retry",
            "message",
            "pause",
            "resume",
            "group",
            "ungroup",
        ):
            raise WebRequestError(400, "不支持的领队操作")
        current = path == self._session_file()
        session = self._active if current else self._background.get(path)
        if not current and all(p != path for _, _, p, _ in self._session_index.primary()):
            raise WebRequestError(400, "只能选择主会话")
        runtime = session.runtime if session else None
        candidate = runtime or self.runtime
        if action in ("promote", "assign", "message", "retry", "resume", "decide") and (
            not isinstance(candidate, GeneralAgent) or not candidate.lead_available
        ):
            raise WebRequestError(403, "当前配置不允许领队派工")
        if action in ("promote", "demote") and session and session.turn:
            self._pending_role[path] = str(action)
            return self.lead_status()
        if action in ("promote", "demote") and self._busy_path(path):
            raise WebRequestError(409, "请等待后台任务结束")
        store = (
            runtime.session
            if runtime
            else SessionStore(path, cwd=self.cwd, backend=self.session_backend)
        )
        if store is None or store.path.resolve() != path:
            raise WebRequestError(400, "找不到绑定会话")
        try:
            ident = store.ensure_id()
            if action == "read_task":
                return self._lead.store.read_task(ident, payload.get("task_id"))
            if action == "read_report":
                return self._lead.store.read_report(
                    ident, payload.get("report_id"), payload.get("offset", 0)
                )
            if action == "assign" and payload.get("target"):
                target = self._session_path_from({"path": payload["target"]})
                header = SessionStore(target, cwd=self.cwd, backend=self.session_backend).header
                if not header:
                    raise ValueError("请选择工作区普通会话")
                payload = {**payload, "target": header.id}
            self._lead.store.command(ident, {**payload, "path": str(path)})
            if action in ("promote", "demote"):
                if isinstance(runtime, GeneralAgent):
                    runtime.sync_lead()
                self._publish(WireEvent(type="settings_changed", data={}))
            self._lead.notify()
            return self.lead_status()
        except (ValueError, SessionError, OSError) as error:
            raise WebRequestError(409, str(error)) from error

    async def _deliver_lead(self, item: Delivery) -> LeadResult:
        path = item.path
        if path == self._session_file():
            session = self._active
        else:
            session = self._background.get(path)
            if session is None:
                session = self._build_session(str(path), failure="无法打开执行会话", resume=True)
                self._sleeping.pop(path, None)
                self._keep_background(path, session)
        self._check_turn(session)
        run = _Run(session.events.latest_id, False)
        session.latest = run
        session.history_snapshot = None
        session.turn = asyncio.current_task()
        session.interaction.enabled = False
        self._publish(WireEvent(type="sessions_updated", data={}))
        try:
            await self._drive(session, item.prompt(), delegated=True)
            if run.cancelled or (run.error and run.error != session.runtime.error_message):
                raise ValueError(run.error or "执行已停止")
            return result_text(session.runtime)
        finally:
            if self._background.get(path) is session and not session.busy:
                self._background.pop(path)
                await self._retire(session)

    def overview(self, *, tasks: bool = True) -> dict[str, JsonValue]:
        """当前会话的运行现场: 子代理, 定时任务, 任务树."""
        return self._submit(self._overview(tasks=tasks))

    @property
    def _session_cwd(self) -> str:
        return self.runtime.cwd if isinstance(self.runtime, GeneralAgent) else self.cwd

    def _pr_available(self) -> bool:
        runtime = self.runtime
        if not isinstance(runtime, GeneralAgent) or not runtime.pr_available:
            return False
        return is_main_branch(Path(self._session_cwd))

    def review(self, base: str) -> dict[str, JsonValue]:
        if base not in {"worktree", "branch", "pr"}:
            raise WebRequestError(400, "无效的评审范围")
        return self._submit(self._review(base))

    async def _review(self, base: str) -> dict[str, JsonValue]:
        session = self._active
        cwd = Path(self._session_cwd).resolve()
        if base == "pr":
            result = await asyncio.to_thread(self._review_pr, cwd)
            result["review_language"] = review_language(
                self._output_language, session.runtime.session_host().session_entries()
            )
        else:
            result = await asyncio.to_thread(review_scope, cwd, base)
        if session is not self._active or cwd != Path(self._session_cwd).resolve():
            raise WebRequestError(409, "会话已变化, 请刷新评审")
        result["session_id"] = session.client_id
        file = self._session_file()
        result["path"] = str(file) if file is not None else session.path
        return result

    def _review_pr(self, cwd: Path) -> dict[str, JsonValue]:
        url = self._current_pr_url()
        if url is None:
            return {"error": "当前会话还没有成功提交的 PR。"}
        try:
            return {"pr": review_pr(cwd, url)}
        except (OSError, ValueError) as error:
            return {"error": f"无法读取 PR · {error}"}

    def _review_only(self, record: JsonValue, language: str) -> bool:
        if not isinstance(record, dict) or not is_fresh_record(record):
            return False
        if "review_language" not in record:
            return self._output_language == "auto"
        return record["review_language"] == language

    def changeset(self, base: str, *, progress: bool = False) -> dict[str, JsonValue]:
        if base not in {"worktree", "branch"}:
            raise WebRequestError(400, "无效的评审范围")
        return self._submit(self._changeset(base, progress=progress))

    async def _changeset(self, base: str, *, progress: bool = False) -> dict[str, JsonValue]:
        session = self._active
        # 进度按整份字典替换。先取快照, 避免把旧记录和读取期间完成的状态一起返回。
        run = session.review_run
        if progress:
            file = self._session_file()
            return {
                "session_id": session.client_id,
                "path": str(file) if file is not None else session.path,
                "run": run,
            }
        cwd = Path(self._session_cwd).resolve()
        entries = await asyncio.to_thread(self._session_entries)
        version: ChangeVersion | None = None
        error: str | None = None
        try:
            version = await asyncio.to_thread(change_version, cwd, base)
        except (OSError, ValueError) as exc:
            error = str(exc) or "无法读取变更版本"
        if session is not self._active or cwd != Path(self._session_cwd).resolve():
            raise WebRequestError(409, "会话已变化, 请刷新评审")
        requirement = requirement_from(entries)
        records = current_records(
            entries,
            version.key if version is not None else "",
            requirement.source if requirement is not None else "",
        )
        file = self._session_file()
        language = review_language(self._output_language, entries)
        return {
            "session_id": session.client_id,
            "path": str(file) if file is not None else session.path,
            "version": version.to_dict() if version is not None else None,
            "review_language": language,
            "review_only": self._review_only(records["changeset"], language),
            "requirement": requirement.to_dict() if requirement is not None else None,
            "changeset": records["changeset"],
            "review": records["review"],
            "run": run,
            "error": error,
        }

    def run_changeset(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """评审台的变更动作: 生成跑内置评审员, 提 PR 发给会话。"""
        return self._submit(self._run_changeset(payload))

    async def _run_changeset(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if set(payload) - {"base", "action"}:
            raise WebRequestError(400, "变更评审只接受 base 与 action")
        raw_base = payload.get("base")
        base = "worktree" if raw_base is None else raw_base
        if not isinstance(base, str) or base not in {"worktree", "branch"}:
            raise WebRequestError(400, "无效的评审范围")
        raw_action = payload.get("action", "review")
        if not isinstance(raw_action, str) or raw_action not in {"review", "pr"}:
            raise WebRequestError(400, "无效的变更动作")
        session = self._active
        cwd = Path(self._session_cwd).resolve()
        entries = await asyncio.to_thread(self._session_entries)
        requirement = requirement_from(entries)
        if requirement is None:
            raise WebRequestError(400, "当前会话没有可用的用户需求原文, 无法运行变更评审")
        try:
            version = await asyncio.to_thread(change_version, cwd, base)
        except (OSError, ValueError) as error:
            raise WebRequestError(400, str(error) or "无法读取变更版本") from error
        if session is not self._active or cwd != Path(self._session_cwd).resolve():
            raise WebRequestError(409, "会话已变化, 请刷新评审")
        records = current_records(entries, version.key, requirement.source)
        if raw_action == "pr":
            record = records["changeset"]
            if not isinstance(record, dict):
                raise WebRequestError(400, "还没有变更说明, 请先运行变更评审")
            if record.get("stale") is True:
                raise WebRequestError(400, "变更说明已过期, 请先重新运行变更评审")
            prompt = changeset_pr_prompt(base, cast(dict[str, JsonValue], record), requirement)
            return {"ok": True, "send": [send_item(prompt, "通过评审并提 PR")]}
        running = session.review_run
        if isinstance(running, dict) and running.get("status") == "running":
            raise WebRequestError(409, "评审正在生成, 请稍候")
        language = review_language(self._output_language, entries)
        review_only = self._review_only(records["changeset"], language)
        session.review_run = {
            "status": "running",
            "stage": "evidence",
            "base": base,
            "review_only": review_only,
            "error": None,
        }
        session.review_task = asyncio.create_task(self._review_task(session, base, review_only))
        return {"ok": True}

    async def _review_task(self, session: _Session, base: str, review_only: bool) -> None:
        """在后台跑完一次内置评审, 把阶段与结局写回会话的 review_run."""

        def update(**fields: JsonValue) -> None:
            current = session.review_run
            if current is None:
                return
            session.review_run = {**current, **fields}

        def on_stage(stage: Stage) -> None:
            update(stage=stage)

        try:
            await run_review(
                session.runtime,
                provider=session.provider,
                model=session.model,
                base=base,
                review_only=review_only,
                on_stage=on_stage,
            )
        except asyncio.CancelledError:
            update(status="failed", error="生成已取消")
            raise
        except Exception as error:  # 模型或工具层失败都落到面板上
            update(status="failed", error=str(error) or "生成失败")
            return
        entries = await asyncio.to_thread(
            self._entries_at, Path(session.path) if session.path is not None else None
        )
        problem = await asyncio.to_thread(
            verify_records, entries, Path(session.runtime.cwd), base, review_only=review_only
        )
        if problem is None:
            update(status="done", stage="done", error=None)
        else:
            update(status="failed", error=problem)

    def _session_entries(self) -> list[SessionEntry]:
        return self._entries_at(self._session_file())

    def _entries_at(self, target: Path | None) -> list[SessionEntry]:
        if target is None or not self.session_backend.exists(target):
            return []
        try:
            return SessionStore(target, cwd=self.cwd, backend=self.session_backend).branch()
        except (OSError, SessionError, ValueError):
            return []

    def _current_pr_url(self) -> str | None:
        target = self._session_file()
        if target is None or not self.session_backend.exists(target):
            return None
        try:
            entries = SessionStore(target, cwd=self.cwd, backend=self.session_backend).entries()
        except (OSError, SessionError, ValueError):
            return None
        prs = created_prs(entries)
        return prs[-1][0] if prs else None

    def _can_create_worktree(self) -> bool:
        if self._is_leader():
            return False
        return (
            self._session_builder is not None
            and self.session_path is not None
            and not self._active.busy
            and self.runtime.approval_mode != "read-only"
            and Path(self._session_cwd).resolve() == Path(self.cwd).resolve()
            and self.runtime.session_empty
        )

    async def _overview(self, *, tasks: bool = True) -> dict[str, JsonValue]:
        while True:
            session = self._active
            cwd = Path(self._session_cwd).resolve()
            branch, committed = await asyncio.to_thread(branch_status, cwd)
            if session is self._active:
                break
        if tasks and isinstance(self.runtime, GeneralAgent):
            self.runtime.team_board.refresh()
        result = self._overview_payload(include_tasks=tasks)
        result["git"] = {
            "branch": branch,
            "worktree": cwd != Path(self.cwd).resolve(),
            "can_create": committed and self._can_create_worktree(),
            "cwd": str(cwd),
            "session": session.client_id,
        }
        return result

    def preview_file(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._preview_file(payload))

    def file_preferences(
        self, payload: dict[str, JsonValue], *, pick: bool
    ) -> dict[str, JsonValue]:
        try:
            if not payload:
                return {"path": self._file_apps.pick()} if pick else preferences()
            if pick or set(payload) != {"settings"}:
                raise WebRequestError(400, "无效的文件设置请求")
            return self._file_apps.save(payload["settings"])
        except ValueError as error:
            raise WebRequestError(400, str(error)) from error
        except OSError as error:
            raise WebRequestError(400, "无法选择应用" if pick else "无法保存文件设置") from error

    def _file_source(self, payload: dict[str, JsonValue]) -> FileSource:
        path, ident = payload.get("path"), payload.get("attachment")
        files = self._active.attachments
        folder = attachments_dir()
        if isinstance(ident, str) and "path" not in payload:
            ref = files.get(ident)
            if ref is None:
                raise WebRequestError(404, "当前会话没有这个附件")
            return FileSource(folder, ref.filename, ref.id, ref.name)
        if isinstance(path, str) and "attachment" not in payload:
            requested = Path(path.replace("\\", "/"))
            if requested.parent == folder:
                ref = files.get(requested.name[:32])
                if ref and requested == folder / ref.filename:
                    return FileSource(folder, ref.filename, ref.id, ref.name)
            return FileSource(Path(self._session_cwd), path)
        raise WebRequestError(400, "请指定文件路径或附件 ID")

    async def _locate(self, source: FileSource) -> FileSource | list[FileSource]:
        session = self._active
        folder = attachments_dir()
        attachments = tuple(
            FileSource(folder, ref.filename, ref.id, ref.name)
            for ref in session.attachments.values()
            if ref.name == source.path
        )
        sources = await asyncio.to_thread(locate, source, attachments, tuple(session.recent_files))
        if session is not self._active or self._switching:
            raise WebRequestError(409, "会话已切换")
        return sources

    async def _preview_file(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        session = self._active
        if self._switching or payload.get("session_id") != session.client_id:
            raise WebRequestError(409, "会话已变化, 请刷新后再打开文件")
        offset, line = payload.get("offset", 0), payload.get("line", 1)
        if type(offset) is not int or type(line) is not int:
            raise WebRequestError(400, "无效的预览位置")
        source = self._file_source(payload)
        try:
            if not offset:
                match = await self._locate(source)
                if isinstance(match, list):
                    return choices(match)
                source = match
            settings = await asyncio.to_thread(preferences)
            page = await asyncio.to_thread(
                source.preview,
                settings,
                offset=offset,
                line=line,
                builtin=payload.get("builtin") is True,
            )
        except PreviewError as error:
            raise WebRequestError(400, str(error)) from error
        if session is not self._active:
            raise WebRequestError(409, "会话已切换")
        return page

    def raw_file(self, payload: dict[str, JsonValue]) -> RawFile:
        return self._submit(self._raw_file(payload))

    async def _raw_file(self, payload: dict[str, JsonValue]) -> RawFile:
        session = self._active
        if self._switching or payload.get("session_id") != session.client_id:
            raise WebRequestError(409, "会话已变化, 请刷新后再打开文件")
        source = self._file_source(payload)
        try:
            raw = await asyncio.to_thread(read_raw, source.root, source.path)
        except PreviewError as error:
            raise WebRequestError(400, str(error)) from error
        if session is not self._active:
            raise WebRequestError(409, "会话已切换")
        return raw

    def open_file(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._open_file(payload))

    async def _open_file(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        session = self._active
        if self._switching or payload.get("session_id") != session.client_id:
            raise WebRequestError(409, "会话已变化, 请刷新后再打开文件")
        source = self._file_source(payload)
        mode, line = payload.get("mode", "external"), payload.get("line", 0)
        if not isinstance(mode, str) or type(line) is not int or not 0 <= line <= 2**53 - 1:
            raise WebRequestError(400, "无效的打开方式或行号")
        result: dict[str, JsonValue] = {"ok": True}
        folder = payload.get("folder") is True
        try:
            try:
                match = await self._locate(source)
            except PreviewError:
                if not folder and "mode" in payload:
                    raise
                folder = True
            else:
                if isinstance(match, list):
                    return choices(match)
                source = match
            if not folder:
                if mode == "choose":
                    try:
                        selected = await asyncio.to_thread(self._file_apps.pick, remember=False)
                    except OSError:
                        raise WebRequestError(400, "无法选择应用") from None
                    if not selected:
                        return {"cancelled": True}
                    settings: dict[str, JsonValue] = {"default": selected}
                else:
                    settings = await asyncio.to_thread(preferences)
                target, _ = await asyncio.to_thread(resolve_file, source.root, source.path)
                if session is not self._active or self._switching:
                    raise WebRequestError(409, "会话已切换")
                try:
                    await asyncio.to_thread(
                        opener.launch, target, settings, mode, line, open_with_system
                    )
                except OSError:
                    if "mode" in payload:
                        raise WebRequestError(400, "外部打开失败, 请检查应用设置") from None
                    folder = True
            if folder:
                if session is not self._active or self._switching:
                    raise WebRequestError(409, "会话已切换")
                await self._open_folder(source.root, source.path)
                result["folder"] = True
        except ValueError as error:
            raise WebRequestError(400, str(error)) from error
        if session is not self._active:
            raise WebRequestError(409, "会话已切换")
        return result

    async def _open_folder(self, root: Path, path: str) -> None:
        folder = await asyncio.to_thread(containing_directory, root, path)
        try:
            await asyncio.to_thread(open_with_system, folder)
        except OSError:
            raise WebRequestError(400, "系统无法打开文件所在目录") from None

    def open_session_dir(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._open_session_dir(payload))

    async def _open_session_dir(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        path = self._session_path_from(payload, allow_archived=True)
        try:
            await asyncio.to_thread(open_with_system, path.parent)
        except OSError:
            raise WebRequestError(400, "系统无法打开会话目录") from None
        return {"ok": True}

    def client_request(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._client_request(payload))

    def _client_snapshot(
        self,
        previous: JsonValue = None,
        *,
        include_skills: bool = False,
        task_cursor: JsonValue = None,
    ) -> dict[str, JsonValue]:
        run = self._active.latest
        revision = (
            f"{self._active.client_id}:{self.runtime.projection_leaf or ''}:"
            f"{self.runtime.context_window}:{self.runtime.approval_mode}:{int(self._sandbox)}"
        )
        if include_skills:
            revision += ":skills"
        messages = None
        stats = None
        commands: list[JsonValue] | None = None
        if previous != revision:
            view = self.runtime.history()
            stats = self._active.stats()
            commands = [entry.to_dict() for entry in self.commands()]
            messages = _history_messages(
                view.messages,
                self._history_source(view),
                entry_ids=view.message_ids,
                attachments=self._active.attachments,
                include_skills=include_skills,
                marks=view.marks,
            )
            for message in messages:
                if isinstance(message, dict):
                    images = message.pop("images", None)
                    if isinstance(images, list):
                        message["image_count"] = len(images)
        board = self.runtime.team_board if isinstance(self.runtime, GeneralAgent) else None
        if previous is None and board is not None:
            board.refresh()
        cursor = f"{self._active.client_id}:{board.revision if board else 0}"
        tasks: list[JsonValue] | None = None
        if task_cursor != cursor:
            tasks = [t.to_payload() for t in board.list()] if board else []
        draft = self._active.events.draft() if self.running else {}
        return {
            "session_id": self._active.client_id,
            "leader": self._is_leader(),
            "model": self.model,
            "provider": self.provider,
            "thinking": self.runtime.thinking_level or "",
            **self._approval_payload(),
            "auto_review": self._auto_review,
            "sandbox": self._sandbox,
            "commands": commands,
            "stats": stats,
            "queued": self._queued_messages(),
            "can_submit": True,
            "cwd": str(Path(self._session_cwd).resolve()),
            "running": self.running,
            "compacting": self.runtime.compacting,
            "compaction_result": self._active.compact_result_payload(),
            "turn_id": run.id if run else "",
            "revision": revision,
            "messages": messages,
            "tasks": tasks,
            "task_cursor": cursor,
            "error": run.error if run and not run.cancelled else "",
            "issue": self._active.events.issue,
            "draft": draft.get("text", ""),
            "draft_thinking": draft.get("thinking", ""),
            "tool_progress": list(self._active.events.generating.values()) if self.running else [],
            "pending": self._active.pending(),
        }

    def _client_sessions(self) -> dict[str, dict[str, JsonValue]]:
        result: dict[str, dict[str, JsonValue]] = {}
        for row in cast(list[dict[str, JsonValue]], self.sessions()["sessions"]):
            ident = self._active.client_id if row["current"] else row["id"]
            if isinstance(ident, str) and (row["current"] or ident not in result):
                result[ident] = row
        return result

    async def _client_request(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        method = payload.get("method")
        ident = payload.get("session_id")
        include_skills = payload.get("include_skills") is True
        if method == "snapshot":
            await self._refresh_approvals()
            return self._client_snapshot(
                payload.get("revision"),
                include_skills=include_skills,
                task_cursor=payload.get("task_cursor"),
            )
        if method == "sessions":
            return {
                "sessions": [
                    {
                        "id": key,
                        "title": row["title"] or row["name"],
                        **({"leader": True} if row.get("leader") else {}),
                        **({"prs": row["prs"]} if "prs" in row else {}),
                        **(
                            {"review_verdict": row["review_verdict"]}
                            if "review_verdict" in row
                            else {}
                        ),
                    }
                    for key, row in self._client_sessions().items()
                ]
            }
        if method == "new" or method == "load":
            if method == "load" and ident == self._active.client_id:
                return self._client_snapshot(include_skills=include_skills)
            if method == "new":
                await self._switch_session({}, new=True, keep_empty=True)
            else:
                row = self._client_sessions().get(ident) if isinstance(ident, str) else None
                if not row:
                    raise WebRequestError(404, "找不到此工作区的会话")
                await self._switch_session({"path": row["path"]}, new=False, keep_empty=True)
            return self._client_snapshot(include_skills=include_skills)
        if method == "events":
            for owner, completed, buffer in reversed(self._completed):
                if owner == ident and completed.id == payload.get("turn_id"):
                    return self._client_events(buffer, completed, payload.get("cursor"), None)
        session = self._active
        if ident != session.client_id:
            detached = next(
                (item for item in self._background.values() if item.client_id == ident), None
            )
            if method not in ("events", "respond", "cancel") or not detached:
                raise WebRequestError(409, "会话已切换, 请重新加载")
            session = detached
        if method == "lead":
            action = payload.get("action")
            if action == "mail":
                return self._lead.store.recent_mail(session.client_id)
            if action == "status":
                return self.lead_status()
            if action not in ("promote", "demote", "resume", "pause", "group", "ungroup"):
                raise WebRequestError(400, "不支持的领队操作")
            return self._change_lead({"action": action, "path": self.session_path})
        if method == "models":
            try:
                providers = load_providers()
            except ProviderError as error:
                raise WebRequestError(400, str(error)) from error
            return {
                "models": [
                    f"{provider.id}/{model.id}"
                    for provider in providers.values()
                    for model in provider.models
                ]
            }
        if method == "actions":
            return {"actions": self._quick_actions_payload()}
        if method == "action":
            result = await self._run_quick_action(
                {"id": payload.get("id"), "enabled": payload.get("enabled")}
            )
            return {"output": result["output"], "send": result["send"]}
        if method == "rewind":
            entry_id = payload.get("entry_id")
            if not isinstance(entry_id, str) or not entry_id:
                raise WebRequestError(400, "entry_id 必须是非空字符串")
            if self.running or self._active.busy:
                raise WebRequestError(409, "已有运行中的轮次")
            if self._switching:
                raise WebRequestError(409, "会话切换中, 请稍后再试")
            try:
                session.runtime.rewind_user_message(entry_id)
            except SessionError as error:
                raise WebRequestError(400, str(error)) from error
            session.events.publish(WireEvent(type="history_changed", data={}))
            return self._client_snapshot(include_skills=include_skills)
        if method == "fork":
            source = self._session_file()
            if source is None:
                raise WebRequestError(400, "未绑定会话文件")
            await self._fork_session({"path": str(source), "entry_id": payload.get("entry_id")})
            return self._client_snapshot(include_skills=include_skills)
        if method == "compact":
            if self._switching or self._active.unselected:
                raise WebRequestError(409, "请先选择会话或新建对话")
            if self._active.busy or self.runtime.compacting:
                raise WebRequestError(409, "请在本轮结束后压缩上下文")
            await self._start_compact(session)
            return {"ok": True}
        if method == "respond":
            await self._respond(
                {
                    **{k: v for k, v in payload.items() if k != "method"},
                    "session_id": session.runtime.session_id,
                },
                session,
            )
            return {"ok": True}
        if method in ("submit", "steer", "take") and (self._switching or session.pending()):
            raise WebRequestError(409, "会话正在切换或有待答请求, 请刷新后重试")
        if method in ("start", "submit"):
            text, images, files = chat_request(payload)
            if method == "submit":
                self._check_client_message(text, files)
                if self.running:
                    await self._steer(text.strip(), images=images)
                    return {"queued": True}
            if self.running and text.split(maxsplit=1)[:1] != ["/settings"]:
                raise WebRequestError(409, "已有运行中的轮次")
            result = await self._chat(text, images, True, files=files)
            if "output" in result:
                return {"turn_id": "", "cursor": self.events.latest_id, "output": result["output"]}
            self._active.events.publish(
                WireEvent(type="client_prompt", data={"text": text.strip()})
            )
            current = session.latest
            assert current is not None
            return {"turn_id": current.id, "cursor": current.start}
        if method == "cancel" and session.runtime.compacting:
            await self._abort(session)
            return {"ok": True}
        run = session.latest
        if run is None or run.id != payload.get("turn_id"):
            raise WebRequestError(409, "轮次已失效, 请重新加载")
        if method == "steer":
            text, images, files = chat_request(payload)
            self._check_client_message(text, files)
            return await self._steer(text.strip(), images=images)
        if method == "take":
            queue, index, item = self._queued_item(payload.get("id"))
            draft = _queued_draft(item)
            del queue[index]
            return draft
        if method == "queue":
            return await self._queue_action(payload)
        if method == "cancel":
            if run.end is None:
                await self._abort(session)
            return {"ok": True}
        if method != "events":
            raise WebRequestError(400, "未知客户端操作")
        return self._client_events(session.events, run, payload.get("cursor"), session.pending())

    @staticmethod
    def _check_client_message(text: str, files: Sequence[FileUpload | str]) -> None:
        command = text.split(maxsplit=1)[:1]
        if files or (command and command[0] in _CHAT_COMMANDS):
            raise WebRequestError(400, "排队只支持普通消息和图片")

    @staticmethod
    def _client_events(
        events: EventBuffer, run: _Run, cursor: JsonValue, pending: dict[str, JsonValue] | None
    ) -> dict[str, JsonValue]:
        done = run.end is not None
        last = run.end if run.end is not None else events.latest_id
        if (
            isinstance(cursor, bool)
            or not isinstance(cursor, int)
            or not run.start <= cursor <= last
        ):
            raise WebRequestError(400, "无效的轮次游标")
        rows: list[JsonValue] = []
        for event in events.events_since(cursor):
            if event.id is None or event.id > last:
                break
            if event.id != cursor + 1:
                raise WebRequestError(409, "事件缓冲已过期, 请重新加载会话")
            cursor = event.id
            if event.type in ("message_update", "tool_start", "tool_end", "run_issue"):
                data = event.data
                if event.type == "tool_end":
                    data = {**data, "is_error": data.get("status") == "error"}
                rows.append({"type": event.type, "data": data})
        if cursor != last:
            raise WebRequestError(409, "事件缓冲已过期, 请重新加载会话")
        return {
            "cursor": cursor,
            "events": rows,
            "pending": None if done else pending,
            "done": done,
            "cancelled": run.cancelled,
            "error": "" if run.cancelled else run.error,
        }

    def _session_file(self) -> Path | None:
        if self.session_path is None:
            return None
        path = Path(self.session_path)
        if not path.is_absolute():
            path = Path(self.cwd).resolve() / path
        with contextlib.suppress(OSError):
            return path.resolve()
        return None

    def _targets_current_session(
        self, target: ScheduleTarget, session_id: str | None, session_file: Path | None
    ) -> bool:
        if target.kind != "session":
            return False
        if (
            target.session_id is not None
            and session_id is not None
            and target.session_id == session_id
        ):
            return True
        if target.session_path is not None and session_file is not None:
            try:
                base = Path(target.cwd) if target.cwd is not None else Path(self.cwd)
                if not base.is_absolute():
                    base = Path(self.cwd).resolve() / base
                target_path = Path(target.session_path)
                if not target_path.is_absolute():
                    target_path = base / target_path
                return target_path.resolve() == session_file
            except OSError:
                return False
        return False

    def _overview_payload(self, *, include_tasks: bool = True) -> dict[str, JsonValue]:
        subagents: list[JsonValue] = []
        scheduled: list[JsonValue] = []
        tasks: list[JsonValue] = []
        history: list[JsonValue] = []
        profile = ""
        session_id = self.runtime.session_id
        session_file = self._session_file()
        if isinstance(self.runtime, GeneralAgent):
            profile = self.runtime.profile.name
            for info in self.runtime.subagent_manager.list_agents():
                if info.parent is None:
                    continue
                subagents.append(
                    {
                        "name": info.name,
                        "parent": info.parent,
                        "status": info.status,
                        "description": info.description,
                        "preset": info.preset,
                        "session_path": info.session_path,
                        "active": info.active,
                        "queued": info.queued,
                        "forked_from": info.forked_from,
                    }
                )
            if self.runtime.schedule is not None:
                for task in self.runtime.schedule.list():
                    payload = task.to_payload()
                    payload["targets_current"] = self._targets_current_session(
                        task.target, session_id, session_file
                    )
                    scheduled.append(payload)
        if include_tasks and isinstance(self.runtime, GeneralAgent):
            board = self.runtime.team_board
            for task in board.list():
                row = task.to_payload()
                row["queued_for"] = board.queued.get(task.id)
                row["actions"] = list(self.runtime.task_actions(task))
                if task.failure:
                    until = board.cooldown_until(task.failure.provider, task.failure.model)
                    if until > int(time.time() * 1000):
                        row["cooldown_until"] = until
                tasks.append(row)
            history.extend(board.history())
        workspace = Path(self.cwd).resolve()
        return {
            "stats": self._active.stats(),
            "pending_interaction": self._active.pending(),
            "issue": self._active.events.issue,
            "workspace": {
                "name": workspace.name or str(workspace),
                "path": str(workspace),
            },
            "profile": profile,
            "session_id": session_id,
            "running": self.running,
            "compacting": self.runtime.compacting,
            "jobs": self.runtime.jobs.listing() if isinstance(self.runtime, GeneralAgent) else [],
            "subagents": subagents,
            "schedule": scheduled,
            **(
                {
                    "tasks": tasks,
                    "task_history": history,
                    "task_revision": self.runtime.team_board.revision
                    if isinstance(self.runtime, GeneralAgent)
                    else 0,
                }
                if include_tasks
                else {}
            ),
            "queued_messages": self._queued_messages(),
            "can_plan": isinstance(self.runtime, GeneralAgent) and self.runtime.can_plan,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    def child_history(self, name: str | None) -> dict[str, JsonValue]:
        return self._submit(self._child_history(name))

    async def _child_history(self, name: str | None) -> dict[str, JsonValue]:
        if not name or not isinstance(self.runtime, GeneralAgent):
            raise WebRequestError(400, "需要当前会话的子代理全名")
        manager = self.runtime.subagent_manager
        try:
            messages = manager.history(name)
        except AgentRegistryError as error:
            raise WebRequestError(404, str(error)) from error
        return {
            "name": name,
            "messages": _history_messages(messages),
            "running": name in manager.running,
        }

    def task_action(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._task_action(payload))

    async def _task_action(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        agent = self.runtime
        if not isinstance(agent, GeneralAgent) or not agent.can_plan:
            raise WebRequestError(403, "当前会话未启用计划编辑")
        if not agent.session_id or payload.get("session_id") != agent.session_id:
            raise WebRequestError(409, "会话已切换, 请刷新")
        task_id = payload.get("id")
        revision = payload.get("expected_revision")
        action = payload.get("action")
        if (
            not isinstance(task_id, str)
            or not isinstance(revision, int)
            or isinstance(revision, bool)
            or not isinstance(action, str)
            or action not in ("remove", "retry", "cancel")
        ):
            raise WebRequestError(400, "需要任务 ID、修订号和操作")
        try:
            await agent.task_action(task_id, revision, action)
        except (ValueError, AgentRegistryError, TeamBoardError) as error:
            raise WebRequestError(409, str(error)) from error
        return self._overview_payload()

    def close_tasks(self, payload: dict[str, JsonValue] | None = None) -> dict[str, JsonValue]:
        """整棵任务树一起完成并关闭: 当前会话所有未 retire 任务都留墓碑."""
        return self._submit(self._close_tasks(payload))

    async def _close_tasks(self, payload: dict[str, JsonValue] | None) -> dict[str, JsonValue]:
        if self.running:
            raise WebRequestError(409, "运行中不能关闭任务树; 等这一轮结束再试")
        if not isinstance(self.runtime, GeneralAgent):
            raise WebRequestError(400, "当前会话没有任务板")
        if not self.runtime.can_plan:
            raise WebRequestError(403, "当前会话未启用计划编辑")
        board = self.runtime.team_board
        if payload and (
            payload.get("session_id") != self.runtime.session_id
            or payload.get("task_revision") != board.revision
        ):
            raise WebRequestError(409, "会话或任务板已变化, 请刷新任务树")
        if self.runtime.subagent_manager.running or board.queued:
            raise WebRequestError(409, "请等待子代理完成后再关闭任务树")
        try:
            closed: list[JsonValue] = list(board.close_all())
        except TeamBoardError as error:
            raise WebRequestError(409, str(error)) from error
        result = self._overview_payload()
        result["closed"] = closed
        return result

    def open_session(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """切到 payload.path 指定的会话文件, 返回切换后的会话列表."""
        return self._submit(self._switch_session(payload, new=False))

    def fork_session(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._fork_session(payload))

    async def _fork_session(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        source = self._session_path_from(payload)
        if self._switching or source != self._session_file():
            raise WebRequestError(409, "当前会话已切换, 请重新选择回复")
        if self._session_builder is None:
            raise WebRequestError(400, "当前服务不支持会话分支")
        store = SessionStore(source, cwd=self._session_cwd, backend=self.session_backend)
        view = store.history()
        ident = payload.get("entry_id")
        if not isinstance(ident, str) or ident not in view.message_ids:
            raise WebRequestError(400, "请选择当前会话中的助手回复")
        index = view.message_ids.index(ident)
        reply = view.messages[index]
        if not isinstance(reply, AssistantMessage):
            raise WebRequestError(400, "只能从助手回复创建分支")
        # 工具调用必须与所有结果一起进入新会话, 否则下一次请求会留下未配对的调用。
        pending = {block.id for block in reply.content if isinstance(block, ToolCall)}
        while pending:
            index += 1
            result = view.messages[index] if index < len(view.messages) else None
            if not isinstance(result, ToolResultMessage) or result.tool_call_id not in pending:
                raise WebRequestError(409, "工具结果不完整, 暂时无法从此处创建分支")
            pending.remove(result.tool_call_id)
        target = view.message_ids[index]
        assert target is not None
        fork = store.fork(target, preserve_edits=True)
        return await self._switch_session({"path": str(fork.path)}, new=False)

    def new_session(self) -> dict[str, JsonValue]:
        """新建时间戳会话文件并切过去, 不删旧文件."""
        return self._submit(self._switch_session({}, new=True))

    def rename_session(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """只写会话内容里的标题, 不改文件名或 SQL 路径主键."""
        return self._submit(self._rename_session(payload))

    async def _rename_session(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        source = self._session_path_from(payload)
        if not self.session_backend.exists(source):
            raise WebRequestError(400, "空会话还没有落盘, 先发一条消息或直接归档")
        title = _session_title(payload.get("name"))
        session = self._active if source == self._session_file() else None
        if session is None:
            session = self._background.get(source)
        if session is None or not session.runtime.set_session_title(title):
            try:
                store = SessionStore(source, cwd=self.cwd, backend=self.session_backend)
                await asyncio.to_thread(
                    store.set_session_info,
                    title,
                )
            except (OSError, SessionError) as error:
                raise WebRequestError(400, f"重命名失败: {error}") from error
        self._publish(WireEvent(type="sessions_updated", data={}))
        return self.sessions()

    def archive_session(
        self, payload: dict[str, JsonValue], *, archived: bool
    ) -> dict[str, JsonValue]:
        return self._submit(self._archive_session(payload, archived=archived), timeout=100)

    async def _archive_session(
        self, payload: dict[str, JsonValue], *, archived: bool
    ) -> dict[str, JsonValue]:
        source = self._session_path_from(payload, allow_archived=True)
        backend = self.session_backend
        if backend.is_archived(source) == archived:
            return self.sessions()
        is_current = source == self._session_file()
        if archived and str(source) == self._lead.store.snapshot()["leader_path"]:
            raise WebRequestError(409, "请先降格领队会话")
        if archived and self._busy_path(source):
            raise WebRequestError(409, "运行中不能归档会话; 等这一轮结束再试")
        if archived and _session_is_empty(source, backend, self.cwd):
            raise WebRequestError(400, "空会话无需归档; 切换到其他会话时会自动关闭")
        if archived and not self._sandbox and self.runtime.approval_mode != "read-only":
            if self._switching:
                raise WebRequestError(409, "会话正在切换")
            self._switching = True
            try:
                await asyncio.to_thread(cleanup_session_worktree, self.cwd, source, backend)
            except (OSError, ValueError) as error:
                raise WebRequestError(400, f"归档前清理失败: {error}") from error
            finally:
                self._switching = False
        replacement = None
        cached = None
        if archived and is_current:
            rows = cast(list[dict[str, JsonValue]], self.sessions()["sessions"])
            target = next((str(row["path"]) for row in rows if not row["current"]), None)
            if target is None:
                replacement = self._unselected_session()
            else:
                cached = self._background.get(Path(target))
                replacement = cached or self._build_session(
                    target, failure="切换会话失败", resume=True
                )
        try:
            if not backend.exists(source):
                backend.touch(source)
            backend.set_archived(source, archived)
        except (OSError, ValueError) as error:
            if replacement is not None and cached is None:
                await self._retire(replacement)
            raise WebRequestError(400, f"更新归档状态失败: {error}") from error
        if archived:
            self._sleeping.pop(source, None)
            if evicted := self._background.pop(source, None):
                await self._retire(evicted)
        if replacement is not None:
            if replacement.path is not None:
                self._background.pop(Path(replacement.path), None)
            await self._activate(replacement)
            self._discard_empty_sessions(keep=self._session_file())
            self._publish_session_changed()
        else:
            self._publish(WireEvent(type="sessions_updated", data={}))
        if self._lead.store.database.exists():
            self._publish(WireEvent(type="lead", data={"archive_changed": True}))
        return self.sessions()

    def _unselected_session(self) -> _Session:
        # 只保留下次打开所需的工作区设置, 不绑定归档文件或分配新会话路径。
        runtime = Runtime(
            stream=self.runtime.stream,
            provider=self.provider,
            model=self.model,
            thinking_level=self.runtime.thinking_level,
            skills=self.runtime.skills,
            cwd=self.cwd,
        )
        return _Session(
            runtime,
            None,
            self.provider,
            self.model,
            WebInteraction(),
            _SessionEvents(self._buffer_size),
            unselected=True,
        )

    def _publish_session_changed(self) -> None:
        path = self.session_path
        self._publish(
            WireEvent(
                type="session_changed",
                data={"path": path, "name": Path(path).name if path else None},
            )
        )

    def _discard_empty_sessions(self, *, keep: Path | None = None) -> None:
        """关闭未归档空会话; 空会话是临时草稿, 切换会话时自动丢弃."""
        keep_path = None if keep is None else keep.resolve()
        backend = self.session_backend
        for mtime, _name, path, size in self._session_index.primary():
            resolved = path.resolve()
            if resolved == keep_path or self._busy_path(resolved):
                continue
            if self._session_fields_at(resolved, mtime, size).get("empty"):
                with contextlib.suppress(OSError):
                    backend.discard(resolved, protect_tasks=True)
                    clear_session_approval(self.cwd, resolved)
                self._session_cache.pop(resolved, None)

    def _keep_background(self, path: Path, session: _Session) -> None:
        self._background[path] = session
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(self._expire_idle())

    async def _expire_idle(self) -> None:
        while self._background and not self._closed:
            await asyncio.sleep(min(30.0, self._idle_seconds / 2))
            for path, session in list(self._background.items()):
                if self._background.get(path) is not session:
                    continue
                try:
                    if not session.can_sleep() or self._lead.store.has_work(path):
                        session.idle_since = None
                        continue
                    now = time.monotonic()
                    if session.idle_since is None:
                        session.idle_since = now
                    if now - session.idle_since < self._idle_seconds:
                        continue
                    backend = self.session_backend
                    if not backend.exists(path) or backend.is_archived(path):
                        continue
                    store = SessionStore(path, cwd=self.cwd, backend=backend)
                    if not store.header or store.header.id != session.runtime.session_id:
                        continue
                    self._background.pop(path)
                    self._sleeping[path] = (
                        session.provider,
                        session.model,
                        session.runtime.thinking_level,
                    )
                    await self._retire(session)
                    self._publish(WireEvent(type="sessions_updated", data={}))
                except Exception:
                    session.idle_since = None
                    logging.exception("无法休眠会话 %s", path)

    async def _activate(self, target: _Session) -> None:
        previous = self._active
        current = self._session_file()
        previous.events.foreground = None
        previous.history_snapshot = None
        self._active = target
        target.events.foreground = self.events
        self._watch_tasks()
        target.idle_since = None
        if target.path:
            self._sleeping.pop(Path(target.path).resolve(), None)
        if (
            current
            and current != self._session_file()
            and (
                previous.busy
                or (
                    previous.runtime.session
                    and previous.runtime.session.header
                    and self.session_backend.exists(current)
                    and not self.session_backend.is_archived(current)
                    and not previous.can_sleep()
                )
            )
        ):
            self._keep_background(current, previous)
            return
        self._switching = True
        try:
            await self._retire(previous)
        finally:
            self._switching = False

    def _assemble(
        self,
        path: str,
        *,
        failure: str,
        approval: ApprovalMode | None = None,
        source: _Session | None = None,
        resume: bool = False,
        interaction: WebInteraction | None = None,
        refresh_skills: bool = False,
        store: SessionStore | None = None,
    ) -> tuple[Runtime, SessionSwitch]:
        origin = source or self._active
        builder = self._session_builder
        if builder is None:
            raise WebRequestError(400, "没有可用的会话装配器, 不能切换会话")
        provider, model = origin.provider, origin.model
        thinking = origin.runtime.thinking_level
        override = None
        try:
            if resume:
                store = SessionStore(path, cwd=self.cwd, backend=self.session_backend)
                saved = self._sleeping.get(Path(path))
                provider, model, thinking = saved or _session_model(store, origin)
                if approval is None and not self._approval_locked:
                    override = session_approval(self.cwd, store)
            switch = SessionSwitch(
                path=path,
                provider=provider,
                model=model,
                thinking=thinking,
                skills=None if refresh_skills else origin.runtime.skills,
                approval=approval or override or self._approvals.effective,
                approval_override=override,
                sandbox=self._sandbox,
                store=store,
                interaction=interaction or WebInteraction(),
            )
            runtime = builder(switch)
        except Exception as error:
            raise WebRequestError(400, f"{failure}: {error}") from error
        return runtime, switch

    def _build_session(
        self,
        path: str,
        *,
        failure: str,
        approval: ApprovalMode | None = None,
        source: _Session | None = None,
        resume: bool = False,
    ) -> _Session:
        runtime, switch = self._assemble(
            path, failure=failure, approval=approval, source=source, resume=resume
        )
        session = _Session(
            runtime,
            path,
            switch.provider,
            switch.model,
            switch.interaction,
            _SessionEvents(self._buffer_size),
            approval_override=switch.approval_override,
        )
        self._bind(session)
        return session

    async def _reload_runtime(self) -> str:
        session = self._active
        if session.busy:
            raise WebRequestError(409, "请在本轮结束后重新加载")
        path = self._session_file()
        if path is None:
            raise WebRequestError(400, "当前会话没有会话文件")
        runtime, switch = self._assemble(
            str(path),
            failure="重新加载失败",
            approval=session.runtime.approval_mode,
            source=session,
            resume=True,
            interaction=session.interaction,
            refresh_skills=True,
        )
        previous = session.runtime
        session.runtime = runtime
        session.provider, session.model = switch.provider, switch.model
        self._bind(session)
        await self._close_runtime(previous)
        self._publish(WireEvent(type="settings_changed", data={}))
        return "已重新加载扩展与技能"

    def _busy_path(self, path: Path) -> bool:
        if path == self._session_file():
            return self._switching or self._active.busy
        session = self._background.get(path)
        return session is not None and session.busy

    async def _switch_session(
        self, payload: dict[str, JsonValue], *, new: bool, keep_empty: bool = False
    ) -> dict[str, JsonValue]:
        if self._switching or (self._active.busy and self.session_path is None):
            raise WebRequestError(409, "当前会话无法切换")
        await self._refresh_approvals()
        if new:
            current = self._session_file()
            reused = None
            if not keep_empty:
                if (
                    current is not None
                    and not self._active.busy
                    and _session_is_empty(current, self.session_backend, self.cwd)
                ):
                    reused = current
                else:
                    reused = _find_empty_session(self._session_index, exclude=current)
            target = (
                str(reused)
                if reused and not self._busy_path(reused)
                else _new_session_path(
                    self._sessions_dir,
                    datetime.now().strftime(_STAMP_FORMAT),
                    avoid=current,
                    backend=self.session_backend,
                )
            )
            # 新会话总是从空文件开始, 清掉空会话里残留的系统提示/元数据.
            if reused is not None and Path(target) == reused:
                try:
                    self.session_backend.discard(reused, protect_tasks=True)
                    clear_session_approval(self.cwd, reused)
                except OSError as error:
                    raise WebRequestError(409, "会话已变化, 请重新选择") from error
        else:
            target = str(self._session_path_from(payload))
            if Path(target) == self._session_file():
                return self.sessions()
        cached = self._background.pop(Path(target).resolve(), None)
        if new and cached is not None:
            await self._retire(cached)
            cached = None
        try:
            selected = cached or self._build_session(target, failure="切换会话失败", resume=not new)
        except WebRequestError:
            if new or Path(target) not in self._sleeping:
                raise
            result = await self._switch_session({}, new=True, keep_empty=True)
            result["warning"] = "恢复失败, 已打开新会话。原会话仍保留在历史中。"
            self._publish(WireEvent(type="run_error", data={"message": result["warning"]}))
            return result
        await self._activate(selected)
        if new:
            self.session_backend.touch(Path(target))
        if not keep_empty:
            self._discard_empty_sessions(keep=Path(target))
        self._publish_session_changed()
        return self.sessions()

    def _session_path_from(
        self, payload: dict[str, JsonValue], *, allow_archived: bool = False
    ) -> Path:
        """校验 open 的 path: 必须是 sessions 目录内的 .jsonl 文件."""
        raw = payload.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise WebRequestError(400, "path 必须是非空字符串")
        candidate = Path(raw.strip())
        if not candidate.is_absolute():
            candidate = Path(self.cwd) / candidate
        try:
            resolved = candidate.resolve()
        except OSError as error:
            raise WebRequestError(400, f"path 解析失败: {error}") from error
        directory = self._sessions_dir
        if resolved.is_relative_to(directory / "children"):
            raise WebRequestError(400, "子代理会话请从会话概览只读查看")
        if resolved.is_relative_to(directory / "workspaces") or not resolved.is_relative_to(
            directory
        ):
            raise WebRequestError(400, f"path 必须在 {directory} 之内")
        if resolved.suffix.lower() != _SESSION_SUFFIX:
            raise WebRequestError(400, f"只能打开 {_SESSION_SUFFIX} 会话文件")
        if not allow_archived and self.session_backend.is_archived(resolved):
            raise WebRequestError(409, "请先恢复已归档的会话")
        if not self.session_backend.exists(resolved):
            current = None if self.session_path is None else Path(self.session_path).resolve()
            if current is not None and resolved == current:
                # 当前新会话还没有写入任何消息, 文件尚未创建; 切回它视为成功.
                return resolved
            raise WebRequestError(404, f"没有这个会话文件: {resolved.name}")
        return resolved

    def history(
        self,
        raw_path: str | None = None,
        *,
        limit: int | None = None,
        before: str | None = None,
        include_nav: bool = True,
    ) -> dict[str, JsonValue]:
        """回放当前或指定会话文件的消息. 当前会话尚未落盘时返回空历史.

        limit 只取最近若干条消息并补齐到完整轮次; before 是上一页的 cursor.
        两个都不传时保持旧行为, 返回完整历史.
        """
        return self._submit(
            self._history(raw_path, limit=limit, before=before, include_nav=include_nav)
        )

    async def _history(
        self,
        raw_path: str | None,
        *,
        limit: int | None = None,
        before: str | None = None,
        include_nav: bool = True,
    ) -> dict[str, JsonValue]:
        if raw_path is None:
            if self.session_path is None:
                return {
                    "path": None,
                    "messages": [],
                    "last_event_id": self.events.latest_id,
                    "file_session": None if self._active.unselected else self._active.client_id,
                    "has_more": False,
                    "cursor": None,
                    "nav": [],
                }
            target = Path(self.session_path).resolve()
        else:
            target = self._session_path_from({"path": raw_path}, allow_archived=True)
        messages: list[JsonValue] = []
        nav: list[JsonValue] = []
        current = target == self._session_file()
        has_more = False
        cursor: str | None = None
        if self.session_backend.exists(target):
            paged = limit is not None or before is not None
            if current:
                view = self._active.paged_history() if paged else self.runtime.history()
            else:
                view = SessionStore(target, cwd=self.cwd, backend=self.session_backend).history()
            try:
                page = (
                    page_history(view, limit=limit, before=before)
                    if paged
                    else HistoryPage(view=view)
                )
            except StaleHistoryCursor as error:
                raise WebRequestError(400, str(error), code=_CURSOR_GONE) from error
            except SessionError as error:
                raise WebRequestError(400, str(error)) from error
            source = self._history_source(view)
            if include_nav:
                nav = _history_nav(view.messages, view.message_ids, source)
            has_more = page.has_more
            cursor = page.cursor
            if current:
                self._active.restore_file_history(page.view.messages)
            messages = _history_messages(
                page.view.messages,
                source,
                entry_ids=page.view.message_ids,
                attachments=self._active.attachments if current else None,
                marks=page.view.marks,
            )
        history: dict[str, JsonValue] = {
            "path": str(target),
            "messages": messages,
            "last_event_id": self.events.latest_id,
            "has_more": has_more,
            "cursor": cursor,
            "nav": nav,
        }
        history["tool_labels"] = dict(self.runtime.tool_labels)
        if current:
            history["file_session"] = self._active.client_id
            history["compacting"] = self.runtime.compacting
        session = self._active if current else self._background.get(target)
        if session and session.turn:
            history["running"] = True
            history["issue"] = session.events.issue
            if session.events.phase:
                history["model_activity"] = session.events.model_activity()
            if draft := session.events.draft():
                history["draft"] = dict(draft)
        return history

    def commands(self) -> list[CommandEntry]:
        """内置命令, 扩展命令与技能. 工具名不在这里出现.

        技能按 `/<技能名>` 列出, 菜单用这个名字做前缀匹配.
        与内置命令或扩展命令同名时改为 `/skill:<技能名>`.
        """
        entries = list(BUILTIN_COMMANDS)
        if isinstance(self.runtime, GeneralAgent) and self.runtime.can_plan:
            entries.append(
                CommandEntry(
                    name="/plan", description="只规划或调整任务树, 本轮不执行", kind="builtin"
                )
            )
        registry = self.runtime.extensions
        if registry is not None:
            for name, command in sorted(registry.commands().items()):
                entries.append(
                    CommandEntry(name=name, description=command.description, kind="extension")
                )
        reserved = self._command_names()
        catalog = self.runtime.skills
        if catalog is not None:
            for skill in catalog.user_skills.values():
                prefix = "/skill:" if skill.name in reserved else "/"
                shown = prefix + skill.name
                entries.append(
                    CommandEntry(
                        name=shown,
                        description=skill.description or skill.when_to_use,
                        kind="skill",
                        argument_hint=skill.argument_hint,
                    )
                )
        return entries

    def _commands_output(self) -> str:
        lines = [
            f"{entry.name}  {entry.description}" if entry.description else entry.name
            for entry in self.commands()
        ]
        return "\n".join(lines)

    def _settings_output(self) -> str:
        level = self.runtime.thinking_level
        thinking = level if level is not None else "未指定"
        sandbox = "开" if self._sandbox else "关"
        approval = str(self.runtime.approval_mode)
        if self._active.pending_approval is not None:
            approval += f" (待生效: {self._active.pending_approval})"
        if self._active.pending_sandbox is not None:
            sandbox += f" (待生效: {'开' if self._active.pending_sandbox else '关'})"
        auto_title = "开" if self._auto_title else "关"
        auto_review = "开" if self._auto_review else "关"
        return (
            f"provider: {self.provider}\nmodel: {self.model}\nthinking: {thinking}\n"
            f"default_approval: {self._approvals.global_mode}\n"
            f"workspace_approval: {self._approvals.workspace or 'inherit'}\n"
            f"session_approval: {self._active.approval_override or 'inherit'}\n"
            f"approval: {approval}\nsandbox: {sandbox}\nauto_title: {auto_title}\n"
            f"auto_title_rounds: {self._auto_title_rounds}\nworktree: {self._worktree}\n"
            f"auto_review: {auto_review}\n"
            f"output_language: {self._output_language}"
        )

    def _builtin_output(self, text: str) -> str:
        if text == "/help":
            return HELP_TEXT
        if text == "/commands":
            return self._commands_output()
        return "关闭页面即可结束会话"

    def _command_names(self) -> set[str]:
        """内置斜杠名加上扩展命令名. 技能不占用这些名字."""
        names = {entry.name[1:] for entry in BUILTIN_COMMANDS} | {"plan", "cmd"}
        registry = self.runtime.extensions
        if registry is not None:
            names.update(registry.commands())
        return names

    def _history_source(self, view: ContextView) -> Callable[[str], str]:
        if not any(
            isinstance(entry, CustomEntry) and entry.custom_kind == IM_DELIVERY_KIND
            for entry in view.entries
        ):
            return self._legacy_skill_source

        def source(text: str) -> str:
            if text.startswith("<im-chat "):
                return delivery_text(text)
            return self._legacy_skill_source(text)

        return source

    def _legacy_skill_source(self, text: str) -> str:
        catalog = self.runtime.skills
        if not catalog:
            return text
        rest = text
        seen: set[str] = set()
        for match in _SKILL_REFERENCE.finditer(text):
            name = match["name"]
            skill = catalog.by_name.get(name)
            if skill and name not in seen and rest.startswith(skill.body + "\n\n"):
                seen.add(name)
                rest = rest[len(skill.body) + 2 :]
                with contextlib.suppress(WebRequestError):
                    if self._expand_skill(rest, legacy=True) == text:
                        return rest
        return text

    def _expand_skill(self, text: str, *, legacy: bool = False) -> str | None:
        """只扫描用户原文。按首次出现顺序添加技能正文, 保留完整请求。"""
        if "/" not in text and not text.startswith("skill:"):
            return None
        catalog = self.runtime.skills
        reserved = self._command_names()
        bodies: dict[str, str] = {}
        for match in _SKILL_REFERENCE.finditer(text):
            name = match["name"]
            explicit = match["explicit"] or match["legacy"]
            if not explicit and (not name or name in reserved):
                continue
            if not name:
                raise WebRequestError(400, "用法: /skill:<名字>")
            skill = (
                (catalog.by_name if legacy else catalog.user_skills).get(name) if catalog else None
            )
            if skill is not None:
                bodies[name] = skill.body
            elif explicit:
                available = ", ".join(sorted(catalog.user_skills)) if catalog else ""
                hint = f"; 可用 {available}" if available else ""
                raise WebRequestError(404, f"未知技能: {name}{hint}")
        return "\n\n".join([*bodies.values(), text]) if bodies else None

    def chat(
        self,
        text: str,
        images: Sequence[ImageContent] = (),
        *,
        interactive: bool = False,
        files: Sequence[FileUpload | str] = (),
        worktree_session: str | None = None,
        edit_entry_id: str | None = None,
        display: str | None = None,
    ) -> dict[str, JsonValue]:
        request = self._chat(
            text, images, interactive, files, worktree_session, edit_entry_id, display
        )
        return self._submit(request, timeout=150 if worktree_session else None)

    async def _chat(
        self,
        text: str,
        images: Sequence[ImageContent],
        interactive: bool,
        files: Sequence[FileUpload | str] = (),
        worktree_session: str | None = None,
        edit_entry_id: str | None = None,
        display: str | None = None,
    ) -> dict[str, JsonValue]:
        """本地命令不提交模型。技能和规划与普通消息共用附件组装路径。"""
        if self._active.unselected:
            raise WebRequestError(409, "请先选择会话或新建对话")
        if self._switching or (
            worktree_session is not None and worktree_session != self._active.client_id
        ):
            raise WebRequestError(409, "会话已切换或正在切换, 请刷新后重试")
        if self.runtime.compacting:
            raise WebRequestError(409, "正在压缩上下文, 请稍后再试")
        await self._refresh_approvals()
        message = text.strip()
        command = message.split(maxsplit=1)[0] if message else ""
        attached = bool(images or files)
        if attached and command in _CHAT_COMMANDS and command != "/plan":
            raise WebRequestError(400, f"{command} 不接收附件, 请移除附件或另发消息")
        if edit_entry_id is not None:
            if worktree_session is not None:
                raise WebRequestError(400, "重新编辑不支持创建 Worktree")
            if command in _CHAT_COMMANDS:
                raise WebRequestError(400, "重新编辑不支持斜杠命令")
        if command == "/compact":
            if message != "/compact":
                raise WebRequestError(400, "用法: /compact, 不带参数")
            if self._active.busy:
                raise WebRequestError(409, "请在本轮结束后压缩上下文")
            session = self._active
            self._publish(WireEvent(type="sessions_updated", data={}))
            try:
                result = await session.runtime.compact_context()
                output = self._record_compact_result(session, result)
                session.events.publish(WireEvent(type="history_changed", data={}))
                return {"ok": True, "output": output, "compaction_applied": result.applied}
            finally:
                self._publish(WireEvent(type="sessions_updated", data={}))
        if command == "/reload":
            if message != "/reload":
                raise WebRequestError(400, "用法: /reload, 不带参数")
            return {"ok": True, "output": await self._reload_runtime()}
        if command == "/plan":
            if message == "/plan" and not attached:
                raise WebRequestError(400, "用法: /plan <目标或调整要求>")
            if not isinstance(self.runtime, GeneralAgent) or not self.runtime.can_plan:
                raise WebRequestError(403, "当前会话未启用计划编辑")
        if command == "/settings":
            parts = message.split(maxsplit=2)
            if len(parts) > 1:
                match parts:
                    case [_, "thinking", level]:
                        await self._update_settings({"thinking": level})
                    case [_, "model", target] if "/" in target:
                        provider, model = target.split("/", 1)
                        await self._update_settings({"provider": provider, "model": model})
                    case [_, ("approval" | "workspace_approval" | "default_approval") as key, mode]:
                        await self._update_settings({key: mode})
                    case [_, "sandbox", choice]:
                        try:
                            enabled = sandbox_choice(choice)
                        except ValueError as error:
                            raise WebRequestError(400, str(error)) from error
                        await self._update_settings({"sandbox": enabled})
                    case [_, "auto_title", choice]:
                        try:
                            enabled = auto_title_choice(choice)
                        except ValueError as error:
                            raise WebRequestError(400, str(error)) from error
                        await self._update_settings({"auto_title": enabled})
                    case [_, "auto_title_rounds", value]:
                        await self._update_settings({"auto_title_rounds": value})
                    case [_, "worktree", choice]:
                        try:
                            mode = worktree_choice(choice)
                        except ValueError as error:
                            raise WebRequestError(400, str(error)) from error
                        await self._update_settings({"worktree": mode})
                    case [_, "output_language", choice]:
                        try:
                            language = output_language_choice(choice)
                        except ValueError as error:
                            raise WebRequestError(400, str(error)) from error
                        await self._update_settings({"output_language": language})
                    case [_, "auto_review", choice]:
                        try:
                            enabled = auto_review_choice(choice)
                        except ValueError as error:
                            raise WebRequestError(400, str(error)) from error
                        await self._update_settings({"auto_review": enabled})
                    case _:
                        raise WebRequestError(
                            400,
                            "用法: /settings thinking <档位>、/settings model <供应商>/<模型>、"
                            "/settings approval <模式|inherit>、"
                            "/settings workspace_approval <模式|inherit>、"
                            "/settings default_approval <模式>、/settings sandbox <on|off>、"
                            "/settings auto_title <on|off>、/settings auto_title_rounds <1-99>、"
                            f"/settings worktree {WORKTREE_USAGE}、"
                            f"/settings output_language {OUTPUT_LANGUAGE_USAGE} 或 "
                            "/settings auto_review <on|off>",
                        )
            return {"ok": True, "output": self._settings_output()}
        if message in ("/help", "/commands", "/quit"):
            return {"ok": True, "output": self._builtin_output(message)}
        if message == "/cmd" or message.startswith("/cmd "):
            return {"ok": True, "output": await self._run_command(message)}
        if not self.provider or not self.model:
            raise WebRequestError(400, "尚未配置模型, 请在「设置 → 模型」中添加供应商和模型")
        self._check_turn(self._active)
        if worktree_session is not None and not self._can_create_worktree():
            raise WebRequestError(409, "只能在可写的新会话中创建 Worktree")
        if edit_entry_id is not None:
            self._check_edit_target(edit_entry_id)
        item, stored = self._input_message(message, images=images, uploads=files, display=display)
        prompt = (
            item if edit_entry_id is not None or images or files or item.source_text else message
        )
        if worktree_session is not None:
            await self._prepare_worktree()
        self._start_turn(prompt, interactive, self._active, edit_entry_id=edit_entry_id)
        if stored:
            self._active.attachments.update((ref.id, ref) for ref in stored)
        answer: dict[str, JsonValue] = {"ok": True}
        if stored:
            answer["file_session"] = self._active.client_id
            answer["files"] = [ref.wire() for ref in stored]
        return answer

    def _check_edit_target(self, edit_entry_id: str) -> None:
        """重新编辑只能针对当前上下文里的一条用户消息."""
        view = self.runtime.context()
        if edit_entry_id not in view.message_ids:
            raise WebRequestError(400, "这条消息不在当前上下文中, 不能重新编辑")
        message = view.messages[view.message_ids.index(edit_entry_id)]
        if not isinstance(message, UserMessage) or not user_turn(message):
            raise WebRequestError(400, "只能重新编辑用户消息")

    async def _prepare_worktree(self) -> None:
        path = self._session_file()
        if path is None:
            raise WebRequestError(400, "未绑定会话文件")
        self._switching = True
        try:
            cwd = await asyncio.to_thread(create_worktree, self.cwd, configure=not self._sandbox)
            try:
                target = await self._bind_worktree(path, cwd)
            except Exception:
                await asyncio.to_thread(rollback_worktree, self.cwd, cwd)
                raise
            await self._activate(target)
        except (OSError, ValueError, SessionError) as error:
            raise WebRequestError(400, f"创建 Worktree 失败: {error}") from error
        finally:
            self._switching = False

    async def _bind_worktree(self, path: Path, cwd: Path) -> _Session:
        backend = self.session_backend
        draft = SessionStore(path, cwd=self.cwd, backend=backend)
        if not draft.is_empty():
            raise WebRequestError(409, "此会话已有消息, 请新建对话")
        # 空会话也可能已写入模式、思考档位和原目录提示。只继承设置, 重新生成提示。
        header = draft.header
        saved = self._active.approval_override
        if header is not None:
            backend.discard(path, protect_tasks=True)
        try:
            fresh = SessionStore(path, cwd=str(cwd), backend=backend)
            fresh.append_custom("tao.worktree", True)
            for entry in draft.entries():
                if isinstance(entry, (CustomEntry, ThinkingLevelChangeEntry, ModelChangeEntry)):
                    fresh.append_entry(entry)
            target = self._build_session(
                str(path), failure="打开 Worktree 失败", approval=self.runtime.approval_mode
            )
            if Path(target.runtime.cwd).resolve() != cwd.resolve():
                await self._retire(target)
                raise WebRequestError(400, "当前服务不支持独立工作目录")
            if saved is not None:
                try:
                    save_session_approval(self.cwd, fresh, saved)
                    target.approval_override = saved
                except OSError:
                    await self._retire(target)
                    raise
            return target
        except Exception:
            backend.discard(path, protect_tasks=True)
            if header is not None:
                backend.install(path, header, draft.events())
            else:
                backend.touch(path)
            raise

    async def _run_command(self, text: str) -> str:
        """跑一条扩展命令, 输出文本与 REPL 同源 (/cmd 分派)."""
        out = io.StringIO()
        err = io.StringIO()
        await _run_extension_command(self.runtime, text, out, err)
        return (out.getvalue() + err.getvalue()).strip()

    def _check_turn(self, session: _Session) -> None:
        if session.turn:
            raise WebRequestError(409, "已有运行中的轮次; 用 /api/steer 插话")
        if session.pending_approval:
            raise WebRequestError(409, "审批模式切换中, 请等待后台任务结束")
        if session.pending_sandbox is not None:
            raise WebRequestError(409, "沙箱切换中, 请等待后台任务结束")

    def _start_turn(
        self,
        prompt: str | UserMessage | None,
        interactive: bool,
        session: _Session,
        *,
        edit_entry_id: str | None = None,
    ) -> None:
        session.interaction.enabled = interactive
        session.history_snapshot = None
        session.latest = _Run(session.events.latest_id, interactive)
        session.turn = asyncio.create_task(
            self._drive(session, prompt, edit_entry_id=edit_entry_id)
        )

    async def _drive(
        self,
        session: _Session,
        prompt: str | list[TextContent | ImageContent] | UserMessage | None,
        *,
        edit_entry_id: str | None = None,
        delegated: bool = False,
    ) -> None:
        run = session.latest
        assert run is not None
        runtime = session.runtime
        events = session.events
        failure: RunIssue | None = None
        started = False
        try:
            stream = (
                runtime.run(prompt, trusted_input=False)
                if delegated
                else runtime.run(prompt)
                if edit_entry_id is None
                else runtime.run(prompt, edit_entry_id=edit_entry_id)
            )
            async for event in stream:
                if not started:
                    started = True
                    if edit_entry_id is not None:
                        # 原位编辑会删掉后面的旧消息, 别的页面手里的分页游标跟着失效。
                        events.publish(WireEvent(type="history_changed", data={}))
                    entry = runtime.last_user_entry_id
                    if isinstance(prompt, UserMessage) and prompt.lead_mail:
                        events.publish(
                            WireEvent(
                                type="user_entry",
                                data={"entry_id": entry, "lead_mail": prompt.lead_mail},
                            )
                        )
                    elif isinstance(prompt, UserMessage) and prompt.queue_id:
                        events.publish(
                            self._encoder.translate(MessageEnd(message=prompt, entry_id=entry))
                        )
                    elif entry is not None:
                        events.publish(WireEvent(type="user_entry", data={"entry_id": entry}))
                if isinstance(event, RunIssue) and event.phase == "failed":
                    failure = event
                if isinstance(event, ToolExecutionEnd) and event.tool_name in {
                    "read",
                    "write",
                    "edit",
                }:
                    info = event.result.structured_content
                    if not event.result.is_error and isinstance(info, dict):
                        path = info.get("path")
                        if isinstance(path, str):
                            session.recent_files.appendleft(path)
                if not isinstance(runtime, GeneralAgent):
                    events.publish(self._encoder.encode(event, runtime.session_id))
                await asyncio.sleep(0)
        except Exception as error:
            run.error = str(error) or "运行失败"
            if failure is None and not runtime.aborted:
                failure = run_failure(error)
                events.publish(self._encoder.encode(failure, runtime.session_id))
        finally:
            session.interaction.stop()
            if run.stopping is not None:
                await run.stopping.wait()
            queued: list[UserMessage] = []
            for queue in (runtime.pending.steering, runtime.pending.follow_up):
                for item in list(queue):
                    if isinstance(item, UserMessage) and item.queue_id:
                        queue.remove(item)
                        queued.append(item)
            session.turn = None
            if session.path and Path(session.path) in self._pending_role:
                action = self._pending_role.pop(Path(session.path))
                try:
                    self._change_lead({"action": action, "path": session.path})
                except WebRequestError as exc:
                    self._publish(WireEvent(type="run_error", data={"message": str(exc)}))
            run.cancelled = runtime.aborted
            run.error = run.error or runtime.error_message or ""
            if run.error:
                data: dict[str, JsonValue] = {"message": run.error, "cancelled": run.cancelled}
                if failure is not None:
                    data["issue"] = failure.to_dict()
                events.publish(WireEvent(type="run_error", data=data))
            run.end = events.latest_id
            self._completed.append((session.client_id, run, events))
            if not self._closed and session.pending_approval:
                await self._finish_approval(session)
            if not self._closed and session.pending_sandbox is not None:
                await self._finish_sandbox(session)
            if (
                queued
                and run.stopping is not None
                and not self._closed
                and not events.closed
                and not session.turn
            ):
                session.runtime.pending.steering.extend(queued[1:])
                self._start_turn(queued[0], run.interactive, session)
            else:
                for item in queued:
                    events.publish(WireEvent(type="queue_returned", data=_queued_draft(item)))
            if session is not self._active or runtime.auto_title_rounds is not None:
                self._publish(WireEvent(type="sessions_updated", data={}))

    def _publish(self, event: WireEvent) -> None:
        if not self._closed:
            self.events.publish(event)

    def _record_compact_result(self, session: _Session, result: CompactionResult) -> str:
        output = compact_text(result)
        session.compact_seq += 1
        session.compact_result = "" if result.applied else output
        return output

    async def _start_compact(self, session: _Session) -> None:
        session.compact_task = asyncio.create_task(self._drive_compact(session))
        # 让任务先跑进 compact_context, 调用方拿到返回时 snapshot 已能看到正在压缩.
        await asyncio.sleep(0)

    async def _drive_compact(self, session: _Session) -> None:
        try:
            result = await session.runtime.compact_context()
            self._record_compact_result(session, result)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            session.compact_seq += 1
            session.compact_result = str(error) or "压缩失败"
        finally:
            session.compact_task = None
            session.events.publish(WireEvent(type="history_changed", data={}))
            session.events.publish(WireEvent(type="sessions_updated", data={}))
            self._publish(WireEvent(type="sessions_updated", data={}))

    def respond(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        self._submit(self._respond(payload))
        return {"ok": True}

    async def _respond(
        self, payload: dict[str, JsonValue], session: _Session | None = None
    ) -> None:
        session = session or self._active
        pending = session.interaction.pending
        if (
            pending is None
            or pending.answer.done()
            or payload.get("session_id") != session.runtime.session_id
            or payload.get("request_id") != pending.id
        ):
            raise WebRequestError(409, "请求已结束或会话已切换")
        try:
            pending.resolve(payload)
        except ValueError as error:
            raise WebRequestError(400, str(error)) from error

    def _input_message(
        self,
        text: str,
        queue_id: str | None = None,
        *,
        images: Sequence[ImageContent] = (),
        uploads: Sequence[FileUpload | str] = (),
        display: str | None = None,
    ) -> tuple[UserMessage, list[Attachment]]:
        if text.split(maxsplit=1)[:1] == ["/compact"]:
            raise WebRequestError(409, "请在本轮结束后压缩上下文")
        if images and _model_image_input(self.provider, self.model) is False:
            raise WebRequestError(
                400,
                f"当前模型 {self.provider}/{self.model} 不支持图片输入; "
                "换一个支持图片输入的模型, 或去掉图片",
            )
        expanded = self._expand_skill(text)
        files: list[Attachment] = []
        listing = ""
        if uploads:
            root = attachments_dir()
            try:
                files = store(root, uploads, self._active.attachments)
            except (OSError, ValueError) as error:
                raise WebRequestError(400, f"保存附件失败: {error}") from error
            listing = manifest(root, files)
        body = "\n\n".join(filter(None, (expanded or text, listing)))
        content: str | list[TextContent | ImageContent] = body
        if images or files:
            content = [TextContent(text=body)] if body else []
            content.extend(images)
        item = UserMessage(
            content=content,
            source_text=display if display is not None else (text if expanded or files else None),
            queue_id=queue_id,
            timestamp=time.time_ns() // 1_000_000,
        )
        return item, files

    def _queued_messages(self) -> list[JsonValue]:
        return [_queued_draft(item, mode) for mode, item in _queued_inputs(self.runtime)]

    def steer(
        self, text: str, display: str | None = None, *, images: Sequence[ImageContent] = ()
    ) -> dict[str, JsonValue]:
        return self._submit(self._steer(text.strip(), display, images=images))

    async def _steer(
        self, text: str, display: str | None = None, *, images: Sequence[ImageContent] = ()
    ) -> dict[str, JsonValue]:
        if text.split(maxsplit=1)[:1] == ["/plan"]:
            raise WebRequestError(409, "请等当前轮次结束再规划")
        if not self.running:
            raise WebRequestError(409, "当前没有运行中的轮次")
        item, _ = self._input_message(text, uuid4().hex, images=images, display=display)
        self.runtime.pending.follow_up.append(item)
        return {"ok": True, "id": item.queue_id, "queued_messages": self._queued_messages()}

    def update_queue(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._queue_action(payload))

    async def _queue_action(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        self._update_queue(payload.get("id"), payload.get("action"), payload.get("text"))
        return {"ok": True, "queued_messages": self._queued_messages()}

    def _queued_item(self, ident: JsonValue) -> tuple[deque[str | UserMessage], int, UserMessage]:
        for queue in (self.runtime.pending.steering, self.runtime.pending.follow_up):
            for index, item in enumerate(queue):
                if isinstance(item, UserMessage) and item.queue_id and item.queue_id == ident:
                    return queue, index, item
        raise WebRequestError(409, "消息已被取走或移除, 无法再修改")

    def _update_queue(self, ident: JsonValue, action: JsonValue, text: JsonValue) -> None:
        queue, index, item = self._queued_item(ident)
        if action == "edit":
            if not isinstance(text, str) or not text.strip():
                raise WebRequestError(400, "消息不能为空")
            if text.split(maxsplit=1)[:1] == ["/plan"]:
                raise WebRequestError(409, "请等当前轮次结束再规划")
            queue[index], _ = self._input_message(
                text.strip(), item.queue_id, images=_queued_images(item)
            )
            return
        if action == "remove":
            del queue[index]
            return
        if action == "promote":
            del queue[index]
            self.runtime.pending.steering.appendleft(item)
            return
        raise WebRequestError(400, "未知排队操作")

    def abort(self) -> dict[str, JsonValue]:
        self._submit(self._abort())
        return {"ok": True}

    async def _abort(self, session: _Session | None = None) -> None:
        session = session or self._active
        if session.runtime.compacting:
            await session.runtime.abort()
            return
        if (
            not session.turn
            and isinstance(session.runtime, GeneralAgent)
            and session.runtime.jobs.running
        ):
            await session.runtime.jobs.cancel_all()
            return
        if not session.turn:
            raise WebRequestError(409, "当前没有运行中的轮次")
        run = session.latest
        assert run is not None
        if run.stopping is not None:
            return
        run.stopping = asyncio.Event()
        session.interaction.stop()
        try:
            await session.runtime.abort()
        finally:
            run.stopping.set()

    def models(self) -> dict[str, JsonValue]:
        """合并后的供应商与模型列表, 供设置下拉与模型配置弹窗读取."""
        try:
            data = models_catalog()
        except ProviderError as error:
            raise WebRequestError(400, str(error)) from error
        data["current"] = {"provider": self.provider, "model": self.model}
        return data

    def update_models(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """把模型配置弹窗的编辑结果写回用户级 models.json."""
        return self._submit(self._update_models(payload))

    async def _update_models(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        try:
            data = save_models_config(
                payload,
                current_provider=self.provider,
                current_model=self.model,
            )
        except ProviderError as error:
            raise WebRequestError(400, str(error)) from error
        data["current"] = {"provider": self.provider, "model": self.model}
        self._refresh_current_stream()
        return data

    def _refresh_current_stream(self) -> None:
        """模型元数据改了以后按同一 provider/model 重建当前流; 失败保留旧流."""
        factory = self._factory
        if factory is None:
            return
        try:
            find_model(find_provider(self.provider), self.model)
        except ProviderError:
            return
        try:
            stream = factory(self.provider, self.model)
        except Exception:  # 工厂是外部实现; 配置已存盘, 这里不把保存变成失败
            return
        self.runtime.set_model(self.provider, self.model)
        self.runtime.set_stream(stream)
        self._publish(WireEvent(type="settings_changed", data={}))

    def settings(self) -> dict[str, JsonValue]:
        return self.update_settings({})

    def _approval_payload(self) -> dict[str, JsonValue]:
        return {
            "approval": self.runtime.approval_mode,
            "session_approval": self._active.approval_override or "inherit",
            "workspace_approval": self._approvals.workspace or "inherit",
            "default_approval": self._approvals.global_mode,
            "pending_approval": self._active.pending_approval,
            "approval_locked": self._approval_locked,
        }

    def _settings_payload(self) -> dict[str, JsonValue]:
        return {
            "provider": self.provider,
            "model": self.model,
            "thinking": self.runtime.thinking_level,
            "format": self.default_format.name,
            "formats": list(format_names()),
            **self._approval_payload(),
            "sandbox": self._sandbox,
            "pending_sandbox": self._active.pending_sandbox,
            "default_sandbox": self._default_sandbox,
            "auto_title": self._auto_title,
            "default_auto_title": self._default_auto_title,
            "auto_title_rounds": self._auto_title_rounds,
            "worktree": self._worktree,
            "output_language": self._output_language,
            "default_output_language": self._default_output_language,
            "auto_review": self._auto_review,
            "tool_labels": dict(self.runtime.tool_labels),
            "pr": isinstance(self.runtime, GeneralAgent) and self.runtime.pr,
            "pr_available": self._pr_available(),
            "brief": isinstance(self.runtime, GeneralAgent) and self.runtime.brief,
            "brief_available": isinstance(self.runtime, GeneralAgent),
            "align": isinstance(self.runtime, GeneralAgent) and self.runtime.align,
            "align_available": isinstance(self.runtime, GeneralAgent),
            "quick_actions": self._quick_actions_payload(),
            "extension_errors": self._extension_errors_payload(),
        }

    def _extension_errors_payload(self) -> list[JsonValue]:
        registry = self.runtime.extensions
        if registry is None:
            return []
        return [{"path": error.path, "error": error.error} for error in registry.errors]

    def _quick_actions_payload(self) -> list[JsonValue]:
        runtime = self.runtime
        registry = runtime.extensions
        if registry is None:
            return []
        rows: list[JsonValue] = []
        for action in registry.quick_actions().values():
            active = (
                runtime.quick_action_active(action.id)
                if isinstance(runtime, GeneralAgent) and action.kind == "switch"
                else False
            )
            rows.append(
                {
                    "id": action.id,
                    "label": action.label,
                    "description": action.description,
                    "icon": action.icon,
                    "kind": action.kind,
                    "at_loop_end": action.at_loop_end,
                    "clear_prompt_on_disable": action.clear_prompt_on_disable,
                    "active": active,
                }
            )
        return rows

    def update_settings(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self._submit(self._update_settings(payload))

    async def _finish_approval(self, session: _Session) -> None:
        if session.executing:
            if session.approval_waiter is None:
                session.approval_waiter = asyncio.create_task(self._wait_for_idle(session))
            return
        if session.pending_approval is None:
            return
        try:
            await self._apply_approval(session, session.approval_override)
        except WebRequestError as error:
            session.pending_approval = None
            session.events.publish(WireEvent(type="settings_changed", data={}))
            session.events.publish(WireEvent(type="run_error", data={"message": str(error)}))

    async def _wait_for_idle(self, session: _Session) -> None:
        try:
            while not self._closed and session.pending_approval and session.executing:
                await asyncio.sleep(0.2)
            if not self._closed and session.pending_approval:
                await self._finish_approval(session)
        finally:
            session.approval_waiter = None

    async def _refresh_approvals(self) -> None:
        if self._approval_locked or self._switching:
            return
        try:
            defaults = ApprovalDefaults.load(self.cwd, self._approvals.global_mode)
        except (OSError, ValueError) as error:
            raise WebRequestError(400, f"读取审批设置失败: {error}") from error
        changed = self._approvals != defaults
        self._approvals = defaults
        for session in [self._active, *self._background.values()]:
            if session.unselected:
                continue
            desired = session.approval_override or defaults.effective
            if desired != (session.pending_approval or session.runtime.approval_mode):
                await self._apply_approval(session, session.approval_override)
        if changed:
            self._publish(WireEvent(type="settings_changed", data={}))

    async def _apply_approval(
        self,
        session: _Session,
        override: ApprovalMode | None,
        *,
        persist: bool = False,
    ) -> None:
        if session.path is None:
            raise WebRequestError(400, "未绑定会话文件")
        mode = override or self._approvals.effective
        store = SessionStore(session.path, cwd=self.cwd, backend=self.session_backend)
        previous = session.runtime
        deferred = mode != previous.approval_mode and session.executing
        runtime, interaction = previous, session.interaction
        if mode != previous.approval_mode and not deferred:
            runtime, switch = self._assemble(
                session.path, failure="切换审批模式失败", approval=mode, source=session, store=store
            )
            interaction = switch.interaction
        if persist:
            try:
                save_session_approval(self.cwd, store, override)
            except (OSError, SessionError, ValueError) as error:
                if runtime is not previous:
                    await self._close_runtime(runtime)
                raise WebRequestError(400, f"保存会话审批模式失败: {error}") from error
        session.approval_override = override
        session.pending_approval = mode if deferred else None
        if runtime is not previous:
            session.runtime, session.interaction = runtime, interaction
            self._bind(session)
        session.events.publish(WireEvent(type="settings_changed", data={}))
        if runtime is not previous:
            await self._close_runtime(previous)
        if deferred and session.turn is None:
            await self._finish_approval(session)

    async def _finish_sandbox(self, session: _Session) -> None:
        if session.executing:
            if session.sandbox_waiter is None:
                session.sandbox_waiter = asyncio.create_task(self._wait_for_sandbox_idle(session))
            return
        if session.pending_sandbox is None:
            return
        try:
            await self._apply_sandbox(session, session.pending_sandbox)
        except WebRequestError as error:
            session.pending_sandbox = None
            session.events.publish(WireEvent(type="settings_changed", data={}))
            session.events.publish(WireEvent(type="run_error", data={"message": str(error)}))

    async def _wait_for_sandbox_idle(self, session: _Session) -> None:
        try:
            while not self._closed and session.pending_sandbox is not None and session.executing:
                await asyncio.sleep(0.2)
            if not self._closed and session.pending_sandbox is not None:
                await self._finish_sandbox(session)
        finally:
            session.sandbox_waiter = None

    async def _apply_sandbox(self, session: _Session, enabled: bool) -> None:
        previous_flag = self._sandbox
        self._sandbox = enabled
        self._sync_host_sandbox(enabled)
        if session.path is None or self._session_builder is None:
            session.pending_sandbox = None
            session.events.publish(WireEvent(type="settings_changed", data={}))
            return
        try:
            fresh = self._build_session(
                session.path,
                failure="切换沙箱失败",
                approval=session.runtime.approval_mode,
                source=session,
            )
        except WebRequestError:
            self._sandbox = previous_flag
            self._sync_host_sandbox(previous_flag)
            raise
        previous = session.runtime
        session.runtime = fresh.runtime
        session.interaction = fresh.interaction
        session.pending_sandbox = None
        self._bind(session)
        session.events.publish(WireEvent(type="settings_changed", data={}))
        if isinstance(previous, GeneralAgent):
            await previous.close()

    def _sync_host_sandbox(self, enabled: bool) -> None:
        services = self._services
        if services is None:
            return
        current = getattr(services, "sandbox", None)
        if isinstance(current, bool):
            cast(Any, services).sandbox = enabled

    async def _set_sandbox(self, enabled: bool) -> None:
        try:
            save_defaults(sandbox=enabled)
        except (OSError, ValueError) as error:
            raise WebRequestError(400, str(error)) from error
        self._default_sandbox = enabled
        if enabled == self._sandbox and self._active.pending_sandbox is None:
            return
        if enabled == self._sandbox:
            self._active.pending_sandbox = None
            self._publish(WireEvent(type="settings_changed", data={}))
            return
        if self._active.executing:
            self._active.pending_sandbox = enabled
            self._publish(WireEvent(type="settings_changed", data={}))
            if not self.running:
                await self._finish_sandbox(self._active)
            return
        await self._apply_sandbox(self._active, enabled)

    async def _update_settings(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        await self._refresh_approvals()
        if not payload:
            return self._settings_payload()
        if self._switching:
            raise WebRequestError(409, "请等会话切换完成后再修改设置")
        if "sandbox" in payload:
            try:
                enabled = sandbox_flag(payload["sandbox"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
            if len(payload) == 1:
                await self._set_sandbox(enabled)
                return self._settings_payload()
        if "auto_title" in payload:
            try:
                auto_title = auto_title_flag(payload["auto_title"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        else:
            auto_title = self._auto_title
        if "auto_title_rounds" in payload:
            try:
                auto_title_rounds = parse_auto_title_rounds(payload["auto_title_rounds"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        else:
            auto_title_rounds = self._auto_title_rounds
        if "worktree" in payload:
            try:
                worktree = worktree_mode(payload["worktree"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        else:
            worktree = self._worktree
        if "auto_review" in payload:
            try:
                auto_review = auto_review_flag(payload["auto_review"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        else:
            auto_review = self._auto_review
        if "output_language" in payload:
            try:
                output_language = output_language_mode(payload["output_language"])
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        else:
            output_language = self._output_language
        default = self._approvals.global_mode
        workspace = self._approvals.workspace
        if payload.keys() & {"approval", "default_approval", "workspace_approval"}:
            if self._approval_locked:
                raise WebRequestError(403, "审批模式已由启动配置锁定")
            try:
                if "default_approval" in payload:
                    default = approval_mode(payload["default_approval"])
                if "workspace_approval" in payload:
                    workspace = approval_override(payload["workspace_approval"])
                if "approval" in payload:
                    if payload.keys() - {"approval", "session_id"} or self.session_path is None:
                        raise WebRequestError(400, "当前会话审批模式需要单独提交")
                    if payload.get("session_id", self._active.client_id) != self._active.client_id:
                        raise WebRequestError(409, "会话已切换, 请在目标会话重新选择审批模式")
                    await self._apply_approval(
                        self._active, approval_override(payload["approval"]), persist=True
                    )
                    return self._settings_payload()
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
        if "management" in payload:
            raise WebRequestError(400, "请从会话菜单升格为领队")
        if "pr" in payload:
            enabled = payload["pr"]
            if not isinstance(enabled, bool) or len(payload) != 1:
                raise WebRequestError(400, "pr 需要单独提交布尔值")
            if not isinstance(self.runtime, GeneralAgent):
                raise WebRequestError(400, "当前代理不支持 PR 模式")
            if enabled and not await asyncio.to_thread(is_main_branch, Path(self._session_cwd)):
                raise WebRequestError(400, "PR 模式需要在主分支上使用")
            try:
                self.runtime.set_pr(enabled)
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
            return self._settings_payload()
        for mode_key, label in (("brief", "人话模式"), ("align", "智能对齐")):
            if mode_key not in payload:
                continue
            enabled = payload[mode_key]
            if not isinstance(enabled, bool) or len(payload) != 1:
                raise WebRequestError(400, f"{mode_key} 需要单独提交布尔值")
            if not isinstance(self.runtime, GeneralAgent):
                raise WebRequestError(400, f"当前代理不支持{label}")
            try:
                if mode_key == "brief":
                    self.runtime.set_brief(enabled)
                else:
                    self.runtime.set_align(enabled)
            except ValueError as error:
                raise WebRequestError(400, str(error)) from error
            return self._settings_payload()
        wire = payload.get("format", self.default_format.name)
        if not isinstance(wire, str) or wire not in format_names():
            raise WebRequestError(400, "未知 SSE 格式")
        raw_thinking = payload.get("thinking")
        level: str | None = None
        if raw_thinking is not None:
            if not isinstance(raw_thinking, str) or raw_thinking not in THINKING_LEVELS:
                raise WebRequestError(
                    400,
                    f"未知思考档位: {raw_thinking}; 可选 {', '.join(THINKING_LEVELS)}",
                )
            level = raw_thinking
        raw_provider = payload.get("provider")
        raw_model = payload.get("model")
        target: tuple[str, str] | None = None
        if raw_provider is not None or raw_model is not None:
            if not isinstance(raw_provider, str) or not isinstance(raw_model, str):
                raise WebRequestError(400, "provider 与 model 必须一起给")
            provider, model = raw_provider.strip(), raw_model.strip()
            if (provider or model) and not (provider and model):
                raise WebRequestError(400, "provider 与 model 必须一起给")
            target = (provider, model) if provider and model else None
        change_format = wire != self.default_format.name
        change_approval = default != self._approvals.global_mode
        change_workspace = workspace != self._approvals.workspace
        change_auto = (auto_title, auto_title_rounds) != (self._auto_title, self._auto_title_rounds)
        change_worktree = worktree != self._worktree
        change_output_language = output_language != self._output_language
        change_auto_review = auto_review != self._auto_review
        stream = self._model_stream(*target) if target is not None else None
        if (
            change_format
            or change_approval
            or change_workspace
            or change_auto
            or change_worktree
            or change_output_language
            or change_auto_review
        ):
            try:
                save_defaults(
                    wire=wire if change_format else None,
                    approval=default if change_approval else None,
                    workspace_approval=(self.cwd, workspace) if change_workspace else None,
                    auto_title=auto_title if change_auto else None,
                    auto_title_rounds=auto_title_rounds if change_auto else None,
                    worktree=worktree if change_worktree else None,
                    output_language=output_language if change_output_language else None,
                    auto_review=auto_review if change_auto_review else None,
                )
            except (OSError, ValueError) as error:
                raise WebRequestError(400, str(error)) from error
            if change_approval and self.on_global_approval_change is not None:
                self.on_global_approval_change(self)
            if change_approval or change_workspace:
                await self._refresh_approvals()
            if change_format:
                self.default_format = create_format(wire)
            if change_auto:
                self._set_auto_title(auto_title, auto_title_rounds)
            if change_worktree:
                self._worktree = worktree
            if change_output_language:
                self._set_output_language(output_language)
            if change_auto_review:
                self._auto_review = auto_review
        if "sandbox" in payload:
            await self._set_sandbox(sandbox_flag(payload["sandbox"]))
        if target is not None and stream is not None:
            self.runtime.set_model(*target)
            self.runtime.set_stream(stream)
            self._active.provider, self._active.model = target
        if level is not None:
            self.runtime.set_thinking_level(level)
        if (
            stream is not None
            or level is not None
            or change_auto
            or change_worktree
            or change_output_language
            or change_auto_review
        ):
            self._publish(WireEvent(type="settings_changed", data={}))
        return self._settings_payload()

    def _set_auto_title(self, enabled: bool, rounds: int) -> None:
        """把新的自动标题配置同步给当前与后台会话. 下一轮结束时按新值决定."""
        self._auto_title = enabled
        self._default_auto_title = enabled
        self._auto_title_rounds = rounds
        effective = rounds if enabled else None
        for session in (self._active, *self._background.values()):
            session.runtime.set_auto_title_rounds(effective)

    def _set_output_language(self, language: str) -> None:
        """把新的输出语言同步给当前与后台会话, 下一条请求生效."""
        self._output_language = language
        self._default_output_language = language
        for session in (self._active, *self._background.values()):
            session.runtime.set_output_language(language)

    def run_quick_action(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """执行一个扩展注册的快捷动作, 返回前端效果与更新后的设置."""
        return self._submit(self._run_quick_action(payload))

    async def _run_quick_action(self, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if set(payload) - {"id", "enabled"}:
            raise WebRequestError(400, "快捷动作只接受 id 与可选的 enabled")
        raw_id = payload.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise WebRequestError(400, "id 必须是非空字符串")
        action_id = raw_id.strip()
        session = self._active
        runtime = session.runtime

        def require_current() -> None:
            if self._active is not session or session.runtime is not runtime:
                raise WebRequestError(409, "会话已切换, 快捷动作已失效")

        registry = runtime.extensions
        action = None if registry is None else registry.quick_actions().get(action_id)
        if action is None or registry is None:
            raise WebRequestError(404, f"未知快捷动作: {action_id}")
        assert registry is not None
        general = runtime if isinstance(runtime, GeneralAgent) else None
        raw_enabled = payload.get("enabled")
        target = False
        if action.kind == "switch":
            if general is None:
                raise WebRequestError(400, "当前代理不支持快捷开关")
            if raw_enabled is None:
                target = not general.quick_action_active(action.id)
            elif isinstance(raw_enabled, bool):
                target = raw_enabled
            else:
                raise WebRequestError(400, "enabled 必须是布尔值")
        elif raw_enabled is not None:
            raise WebRequestError(400, "只有 switch 快捷动作接受 enabled")
        sends: list[JsonValue] = []
        ctx: QuickActionContext | None = None

        async def run_command(name: str, args: str) -> str | None:
            require_current()
            command = registry.commands().get(name)
            if command is None:
                raise ValueError(f"未知命令: {name}")
            outcome = command.handler(args)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            return outcome if isinstance(outcome, str) else None

        async def set_model(provider: str, model: str) -> None:
            require_current()
            target_provider, target_model = provider.strip(), model.strip()
            if not target_provider or not target_model:
                raise ValueError("provider 与 model 必须是非空字符串")
            stream = self._model_stream(target_provider, target_model)
            if stream is not None:
                runtime.set_model(target_provider, target_model)
                runtime.set_stream(stream)
                session.provider, session.model = target_provider, target_model
                session.events.publish(WireEvent(type="settings_changed", data={}))
                if ctx is not None:
                    ctx.provider, ctx.model = target_provider, target_model

        def send_message(text: str) -> None:
            normalized = text.strip()
            if not normalized:
                raise ValueError("send_message 文本不能为空")
            sends.append(send_item(normalized, action.label))

        ctx = QuickActionContext(
            id=action.id,
            active=target,
            cwd=self._session_cwd,
            session_id=runtime.session_id,
            provider=self.provider,
            model=self.model,
            run_command=run_command,
            set_model=set_model,
            send_message=send_message,
        )
        output: str | None = None
        if action.handler is not None:
            try:
                raw_result: object = cast(object, action.handler(ctx))
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result
            except WebRequestError:
                raise
            except Exception as error:
                raise WebRequestError(400, f"快捷动作 {action.id} 失败: {error}") from error
            if raw_result is not None and not isinstance(raw_result, str):
                raise WebRequestError(400, f"快捷动作 {action.id} 返回值必须是字符串或 None")
            output = raw_result
        require_current()
        if action.kind == "switch":
            assert general is not None
            try:
                general.set_quick_action_active(action.id, target)
            except (ValueError, SessionError) as error:
                raise WebRequestError(400, str(error)) from error
        return {
            "ok": True,
            "output": output,
            "send": list(sends),
            "settings": self._settings_payload(),
        }

    def _model_stream(self, provider: str, model: str) -> StreamFn | None:
        """先用工厂造新流, 成功才动 Runtime; 失败保留当前模型与流."""
        if provider == self.provider and model == self.model:
            return None
        if (
            any(_queued_images(item) for _, item in _queued_inputs(self.runtime))
            and _model_image_input(provider, model) is False
        ):
            raise WebRequestError(409, "队列中有图片, 请先发送或取回后再切换到纯文本模型")
        factory = self._factory
        if factory is None:
            raise WebRequestError(400, "没有可用的流工厂, 不能切换模型")
        try:
            return factory(provider, model)
        except Exception as error:  # 工厂是外部实现, 失败只报一行
            raise WebRequestError(400, f"切换模型失败: {error}") from error

    def wire_format(self, name: str | None) -> WireFormat:
        """按 ?format= 取线协议; 不给就用默认."""
        return create_format(name or self.default_format.name)


__all__ = (
    "BUILTIN_COMMANDS",
    "DEFAULT_PORT",
    "HELP_TEXT",
    "HOST",
    "MAX_DISPLAY_CHARS",
    "CommandEntry",
    "FileUpload",
    "ServeOptions",
    "SessionBuilder",
    "SessionSwitch",
    "WebApp",
    "WebRequestError",
    "require_display",
    "send_item",
    "validated_sends",
)
