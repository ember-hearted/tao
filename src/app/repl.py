"""行式 REPL. 同一进程连续对话: 读一行, 跑一轮, 文本写 out, 思考与工具状态写 err.

运行中继续收输入: 普通行作为 follow-up 排队, 等本轮结束再交给 Runtime; 运行中
的 /quit 先中止当前轮再退出. 写与执行类工具执行前问一次 [y/N], 默认拒绝, 回答
与插话共用同一条输入队列. 扩展命令用 /commands 列出, /cmd <名字> [参数] 执行.
/settings 显示当前 provider/model/thinking/approval/sandbox, 并可换档位、模型、
审批或沙箱; 沙箱与审批在空闲时重建会话, 运行中等本轮结束再生效. worktree 设置
Worktree 的存放位置, 默认工作区 .worktree.
缺省每次新建 ~/.tao/sessions/YYYYMMDD-HHMMSS-<会话 id>.jsonl;
--continue 续最近一个会话文件, --session 用显式路径, --new 也是新建.
EOF 退出.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, TextIO

from agent.ask_user import Interaction, Question
from agent.compaction import CompactionResult
from agent.general import GeneralAgent
from agent.im import ImService
from agent.lead import LeadStore
from agent.loop import ThreadedStream
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.prompt import OUTPUT_LANGUAGE_DEFAULT
from agent.runtime import Runtime
from agent.schedule import ScheduleService
from agent.session import (
    JsonlBackend,
    SessionBackend,
    SessionError,
    SessionStore,
    new_session_id,
)
from agent.skills import SkillCatalog
from ai.event import AgentEvent, MessageUpdate
from ai.message import JsonValue, UserMessage
from ai.providers.config import ProviderError, find_model, find_provider
from ai.providers.registry import create_stream
from ai.stream import StreamChunk, StreamFn, StreamRequest

from .agents import (
    build_general_agent,
    resolve_agent_skills,
    resolve_profile,
    write_extension_errors,
)
from .commands_lead import LEAD_HELP, change_lead, lead_action, lead_text
from .credentials import credentials_env
from .host import AgentHost
from .print_mode import _TurnStderr, _write_event
from .session_layout import SessionIndex, scope_session_backend
from .settings import (
    APPROVAL_USAGE,
    APPROVAL_WARNING,
    DEFAULT_APPROVAL,
    DEFAULT_AUTO_TITLE_ROUNDS,
    DEFAULT_WORKTREE_MODE,
    WORKTREE_USAGE,
    ApprovalDefaults,
    approval_mode,
    approval_override,
    auto_review_choice,
    auto_review_config,
    auto_title_choice,
    auto_title_config,
    initial_approvals,
    output_language_choice,
    output_language_config,
    parse_auto_title_rounds,
    sandbox_choice,
    save_defaults,
    save_session_approval,
    worktree_choice,
    worktree_config,
)

_STAMP_FORMAT = "%Y%m%d-%H%M%S"
# 会话文件名: 时间戳, 可选完整会话 id (新文件必有), 旧文件同秒重名还有 -1, -2 后缀.
_STAMP_NAME = re.compile(r"(\d{8}-\d{6})(?:-[0-9a-f]{32})?(?:-\d+)?\.jsonl")
_QUIT = frozenset({"/quit", "/exit", "exit"})
_YES = frozenset({"y", "yes"})
# /settings 与命令行 --thinking 共用的档位. 每一档实际发什么参数由供应商映射表决定.
THINKING_LEVELS = ("off", "low", "medium", "high")
# 按 (provider, model) 造一条流; /settings model 用它验证目标并取新流.
type StreamFactory = Callable[[str, str], StreamFn]


def _accepts_tau(stream: object) -> bool:
    """流能写出 τ 才用这个符号. 没有 encoding 的文本流视为可以."""
    encoding = getattr(stream, "encoding", None)
    if not isinstance(encoding, str) or not encoding:
        return True
    try:
        "τ".encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def repl_prompt(stream: object | None = None) -> str:
    """交互提示. 终端编码放得下 τ 时是 `τ > `, 否则退回 `> `."""
    target = sys.stdout if stream is None else stream
    return "τ > " if _accepts_tau(target) else "> "


def repl_banner(stream: object | None = None) -> str:
    """REPL 启动横幅. 编码放得下 τ 时是 `τ tao`, 否则只写 `tao`."""
    target = sys.stdout if stream is None else stream
    return "τ tao\n" if _accepts_tau(target) else "tao\n"


def _write_banner(out: TextIO) -> None:
    """只在交互终端写横幅. 管道、重定向和 print 模式保持干净."""
    if not getattr(out, "isatty", lambda: False)():
        return
    out.write(repl_banner(out))
    out.flush()


_COMPACT_HELP = "用当前模型生成历史摘要, 保留原始记录"
_HELP = (
    "命令:\n"
    f"  {LEAD_HELP}\n"
    f"  /compact            {_COMPACT_HELP}\n"
    "  /reload             重新加载扩展与技能\n"
    "  /help               显示这段帮助\n"
    "  /settings           显示当前 provider/model/thinking/approval/sandbox\n"
    "  /settings thinking <off|low|medium|high>\n"
    "                      换思考档位, 下一次模型请求生效\n"
    "  /settings model <provider>/<model>\n"
    "                      换模型, 下一次模型请求生效\n"
    f"  /settings approval {APPROVAL_USAGE} 或 inherit\n"
    "  /settings workspace_approval <模式|inherit>   /settings default_approval <模式>\n"
    f"                      {APPROVAL_WARNING}\n"
    "                      默认 workspace-write, 兼容 ask、allow; 旧值 full-access、\n"
    "                      danger-full-access 并入 bypass\n"
    "  /settings auto_review <on|off>\n"
    "                      显示自动审批档位, 默认隐藏\n"
    "  /settings sandbox <on|off>\n"
    "                      开关执行沙箱 (实验性), 默认关闭\n"
    "  /settings auto_title <on|off>\n"
    "                      开关自动更新会话标题, 默认关闭\n"
    "  /settings auto_title_rounds <1-99>\n"
    "                      每多少轮对话更新一次标题\n"
    f"  /settings worktree {WORKTREE_USAGE}\n"
    "                      Worktree 存放位置, 默认工作区 .worktree\n"
    "  /settings output_language <auto|zh|en>\n"
    "                      模型回复语言, 改后下一条请求生效\n"
    "  /commands           列出扩展命令\n"
    "  /cmd <名字> [参数]  执行一条扩展命令\n"
    "  /quit               退出; /exit 与 exit 同效\n"
    "  Ctrl+C              中止当前轮; 连按两次退出\n"
    "空行忽略; 输入一行文字即发送一轮.\n"
    "运行中输入会排队, 本轮结束后再发送; 提问时输入回答或 /skip 跳过。\n"
    "需要审批时会问 [y/N], 输入 y 仅允许本次, 回车拒绝。\n"
    "运行中可用 /settings; 审批与沙箱在本轮结束后生效。\n"
)


@dataclass(frozen=True, slots=True)
class _Line:
    """从输入队列读到的一行; 换行在分派时去掉."""

    text: str


@dataclass(frozen=True, slots=True)
class _Eof:
    pass


@dataclass(frozen=True, slots=True)
class _Interrupt:
    pass


type _InputEvent = _Line | _Eof | _Interrupt
# 一行输入的去向: quit 退出, handled 已由内建或扩展命令处理, text 该跑一轮.
type _Dispatch = Literal["quit", "handled", "text"]


@dataclass(slots=True)
class _Settings:
    """REPL 当前生效的供应商、模型、审批与沙箱."""

    provider: str
    model: str
    factory: StreamFactory | None = None
    approval: ApprovalMode = DEFAULT_APPROVAL
    sandbox: bool = False
    session_path: str | None = None
    stream: StreamFn | None = None
    options: ReplOptions | None = None
    host: AgentHost | None = None
    profile: AgentProfile | None = None
    skills: SkillCatalog | None = None
    gate: Interaction | None = None
    pending_sandbox: bool | None = None
    pending_lead: str | None = None
    pending_approval: ApprovalMode | None = None
    approval_override: ApprovalMode | None = None
    defaults: ApprovalDefaults = field(default_factory=ApprovalDefaults)
    auto_title: bool = False
    auto_title_rounds: int = DEFAULT_AUTO_TITLE_ROUNDS
    worktree: str = DEFAULT_WORKTREE_MODE
    auto_review: bool = False
    output_language: str = OUTPUT_LANGUAGE_DEFAULT


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplOptions:
    provider: str
    model: str
    # 领域 agent: 内置名 (default) 或外部声明路径.
    agent: str | AgentProfile = "default"
    # 显式会话路径, 优先级最高; None 表示按下面两个开关挑.
    session_path: str | None = None
    session_backend: SessionBackend = field(default_factory=JsonlBackend)
    # 续 .tao/sessions 下最近一个会话文件; 与显式路径, new_session 互斥.
    continue_latest: bool = False
    # 显式新建时间戳文件; 缺省也新建, 所以它只影响可读性, 不改变结果.
    new_session: bool = False
    cwd: str = "."
    system: str = ""
    # 思考档位. None 表示不指定, 由供应商默认值决定.
    thinking: str | None = None
    approval: ApprovalMode = DEFAULT_APPROVAL
    approval_locked: bool = False
    sandbox: bool = False
    extensions: tuple[str, ...] = ()
    # 已加载的技能目录, 技能根目录序列, 或 None 表示按默认根发现.
    skills: SkillCatalog | Sequence[str | Path] | None = None
    timeout: float = 60.0
    # 按 (provider, model) 造流; None 表示 run_repl 用 create_stream 加凭据文件自建.
    stream_factory: StreamFactory | None = None


class _InputPump:
    """按需在后台线程读一行, 行交给同一个 future.

    同一时刻最多一个读取: next_event 只在没有等待中的 future 时开新的读取.
    调用方可以先离开 (比如当前轮先结束) 再回来等, 已读到的行留在那个 future
    上, 不会丢. EOF 与 Ctrl+C 各成一个事件.
    """

    def __init__(self, input_fn: Callable[[str], str]) -> None:
        self._input = input_fn
        self._pending: asyncio.Future[_InputEvent] | None = None
        # 持有后台读任务, 免得事件循环把它当临时对象回收.
        self._reader: asyncio.Task[None] | None = None

    def next_event(self) -> asyncio.Future[_InputEvent]:
        """下一次输入. 已有等待中的 future 就复用; 没有就开始一次后台读."""
        if self._pending is None:
            self._pending = asyncio.get_running_loop().create_future()
            self._reader = asyncio.create_task(self._read_one())
        assert self._pending is not None
        return self._pending

    def ack(self) -> None:
        """领走当前事件. 下一次 next_event 会开始新的读取."""
        self._pending = None

    async def _read_one(self) -> None:
        event: _InputEvent
        try:
            text = await asyncio.to_thread(self._input, repl_prompt())
        except EOFError:
            event = _Eof()
        except KeyboardInterrupt:
            event = _Interrupt()
        else:
            event = _Line(text=text)
        self._deliver(event)

    def _deliver(self, event: _InputEvent) -> None:
        future = self._pending
        assert future is not None
        future.set_result(event)


class _ConfirmGate:
    """一次待回答的确认. 回答由输入分派循环从同一条输入队列交进来."""

    def __init__(self, err: TextIO, cwd: str) -> None:
        self.cwd = cwd
        self.enabled = True
        self.err = err
        self._answer: asyncio.Future[str] | None = None
        self._wakeup: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    @property
    def pending(self) -> bool:
        return self._answer is not None and not self._answer.done()

    @property
    def wakeup(self) -> asyncio.Future[None]:
        """有新确认请求时完成; 输入分派循环靠它开始读下一行."""
        return self._wakeup

    async def ask(self) -> str:
        """登记一次等待. 同一时刻只有一个工具准备阶段在等."""
        if not self.enabled or self.pending:
            raise RuntimeError("当前终端无法接收回答")
        answer = asyncio.get_running_loop().create_future()
        self._answer = answer
        if not self._wakeup.done():
            self._wakeup.set_result(None)
        try:
            return await answer
        finally:
            self._answer = None
            self._wakeup = asyncio.get_running_loop().create_future()

    def answer(self, text: str) -> None:
        if not self.pending:
            return
        assert self._answer is not None
        self._answer.set_result(text)

    def deny(self) -> None:
        """没人会再回答时按拒绝收尾, 让钩子不悬着."""
        self.answer("/skip")

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool:
        self.err.write(f"[confirm] {name} {json.dumps(args, ensure_ascii=False)}\n")
        self.err.write(f"工作目录: {self.cwd}\n[y/N] ")
        self.err.flush()
        allowed = (await self.ask()).strip().lower() in _YES
        self.err.write("(allow)\n" if allowed else "(deny)\n")
        self.err.flush()
        return allowed

    async def ask_user(self, question: Question) -> str | None:
        self.err.write(f"[提问] {json.dumps(question.text, ensure_ascii=False)}\n")
        for i, option in enumerate(question.options, 1):
            marker = " [推荐]" if option == question.recommended else ""
            self.err.write(f"  {i}. {json.dumps(option, ensure_ascii=False)}{marker}\n")
        if question.options:
            self.err.write("  直接输入其他内容作为自定义回答\n")
        prompt = "输入选项序号或自定义回答" if question.options else "输入回答"
        while True:
            self.err.write(f"{prompt}, /skip 跳过: ")
            self.err.flush()
            answer = await self.ask()
            if answer == "/skip" or not self.enabled:
                return None
            if not answer.strip():
                self.err.write("请输入回答或选项序号。\n")
                continue
            for i, option in enumerate(question.options, 1):
                if answer == str(i):
                    return option
            return answer


def _describe_commands(runtime: Runtime, out: TextIO) -> None:
    """列出扩展注册的命令与描述. 没有扩展或没注册命令时报一行."""
    registry = runtime.extensions
    commands = {} if registry is None else registry.commands()
    if not commands:
        out.write("没有可用的扩展命令\n")
        out.flush()
        return
    for name in sorted(commands):
        command = commands[name]
        if command.description:
            out.write(f"{name}  {command.description}\n")
        else:
            out.write(f"{name}\n")
    out.flush()


def compact_text(result: CompactionResult) -> str:
    if not result.applied:
        return {
            "empty": "暂无可压缩的历史",
            "unchanged": "摘要未减少上下文, 已保留原文",
            "changed": "压缩期间上下文已变化, 未应用摘要",
            "aborted": "已取消压缩, 已保留原文",
            "busy": "会话正在运行, 请稍后再压缩",
        }[result.status]
    label = {
        "model": "已生成模型摘要",
        "fallback": "模型摘要失败, 已回退到本地摘要",
        "custom": "已生成自定义摘要",
    }[result.status]
    return f"{label}, 折叠 {result.count} 条历史, 估算 {result.before} → {result.after} tokens"


async def _compact_output(runtime: Runtime) -> str:
    return compact_text(await runtime.compact_context())


async def _run_extension_command(runtime: Runtime, text: str, out: TextIO, err: TextIO) -> None:
    """执行 /cmd <名字> [参数]; 未知命令与处理器失败只报错, 不退出."""
    body = text[len("/cmd") :].strip()
    if not body:
        err.write("用法: /cmd <名字> [参数]\n")
        err.flush()
        return
    name, _, args = body.partition(" ")
    registry = runtime.extensions
    command = None if registry is None else registry.commands().get(name)
    if command is None:
        err.write(f"未知命令: {name}\n")
        err.flush()
        return
    try:
        outcome = command.handler(args)
        if inspect.isawaitable(outcome):
            result = await outcome
        else:
            result = outcome
    except Exception as error:  # 命令是外部代码, 失败只报一行
        err.write(f"命令 {name} 失败: {error}\n")
        err.flush()
        return
    if result:
        out.write(f"{result}\n")
        out.flush()


def _write_settings(settings: _Settings, runtime: Runtime, out: TextIO) -> None:
    """打印当前 provider/model/thinking/approval/sandbox. 档位没指定时写一行说明."""
    level = runtime.thinking_level
    thinking = level if level is not None else "未指定"
    sandbox = "开" if settings.sandbox else "关"
    approval = str(settings.approval)
    if settings.options and settings.options.approval_locked:
        approval += " (启动配置已锁定)"
    if settings.pending_approval is not None:
        approval += f" (待生效: {settings.pending_approval})"
    if settings.pending_sandbox is not None:
        sandbox += f" (待生效: {'开' if settings.pending_sandbox else '关'})"
    auto_title = "开" if settings.auto_title else "关"
    auto_review = "开" if settings.auto_review else "关"
    out.write(
        f"provider: {settings.provider}\nmodel: {settings.model}\nthinking: {thinking}\n"
        f"default_approval: {settings.defaults.global_mode}\n"
        f"workspace_approval: {settings.defaults.workspace or 'inherit'}\n"
        f"session_approval: {settings.approval_override or 'inherit'}\n"
        f"approval: {approval}\nsandbox: {sandbox}\nauto_title: {auto_title}\n"
        f"auto_title_rounds: {settings.auto_title_rounds}\nworktree: {settings.worktree}\n"
        f"auto_review: {auto_review}\n"
        f"output_language: {settings.output_language}\n"
    )
    out.flush()


def _change_thinking(runtime: Runtime, level: str, out: TextIO, err: TextIO) -> None:
    """换思考档位. 非法值只报错, 当前档位不动."""
    if not level:
        err.write("用法: /settings thinking <off|low|medium|high>\n")
        err.flush()
        return
    if level not in THINKING_LEVELS:
        err.write(f"未知思考档位: {level}; 可选 {', '.join(THINKING_LEVELS)}\n")
        err.flush()
        return
    runtime.set_thinking_level(level)
    out.write(f"thinking: {level}\n")
    out.flush()


def _change_model(
    runtime: Runtime, settings: _Settings, target: str, out: TextIO, err: TextIO
) -> None:
    """换模型: 先用工厂造新流, 成功才动 Runtime; 失败保留当前模型与流."""
    provider, _, model = target.partition("/")
    provider, model = provider.strip(), model.strip()
    if not provider or not model:
        err.write("用法: /settings model <provider>/<model>\n")
        err.flush()
        return
    if settings.factory is None:
        err.write("没有可用的流工厂, 不能切换模型\n")
        err.flush()
        return
    # 先造新流再改 Runtime: 工厂失败时不会留下半套设置.
    try:
        stream = settings.factory(provider, model)
    except Exception as error:  # 工厂是外部实现, 失败只报一行
        err.write(f"切换模型失败: {error}\n")
        err.flush()
        return
    runtime.set_model(provider, model)
    runtime.set_stream(stream)
    settings.provider = provider
    settings.model = model
    settings.stream = stream
    out.write(f"model: {provider}/{model}\n")
    out.flush()


async def _rebuild_runtime(runtime: Runtime, settings: _Settings) -> GeneralAgent:
    """按当前审批与沙箱重建 Runtime, 保留会话、模型和思考档位."""
    options = settings.options
    stream = settings.stream
    if options is None or stream is None or settings.session_path is None:
        raise RuntimeError("当前 REPL 不能重建会话")
    thinking = runtime.thinking_level
    if not isinstance(runtime, GeneralAgent):
        raise RuntimeError("当前 REPL 不能重建会话")
    await runtime.close()
    rebuilt = replace(
        options,
        provider=settings.provider,
        model=settings.model,
        thinking=thinking,
        approval=settings.approval,
        sandbox=settings.sandbox,
        session_path=settings.session_path,
    )
    return _build_runtime(
        rebuilt,
        stream,
        interaction=settings.gate,
        stream_factory=settings.factory,
        schedule=settings.host.schedule if settings.host is not None else None,
        im=settings.host.im if settings.host is not None else None,
        profile=settings.profile,
        resolved_skills=settings.skills,
    )


async def _apply_pending_runtime(runtime: Runtime, settings: _Settings) -> Runtime:
    if settings.pending_approval is None and settings.pending_sandbox is None:
        return runtime
    if settings.pending_approval is not None:
        settings.approval = settings.pending_approval
        settings.pending_approval = None
    if settings.pending_sandbox is not None:
        settings.sandbox = settings.pending_sandbox
        settings.pending_sandbox = None
        if settings.host is not None:
            settings.host.sandbox = settings.sandbox
    return await _rebuild_runtime(runtime, settings)


async def _handle_settings(
    text: str,
    runtime: Runtime,
    settings: _Settings,
    out: TextIO,
    err: TextIO,
    *,
    running: bool = False,
) -> GeneralAgent:
    if not isinstance(runtime, GeneralAgent):
        raise RuntimeError("REPL 需要 GeneralAgent")
    body = text[len("/settings") :].strip()
    if not body:
        _write_settings(settings, runtime, out)
        return runtime
    name, _, argument = body.partition(" ")
    argument = argument.strip()
    if name == "thinking":
        _change_thinking(runtime, argument, out, err)
        return runtime
    if name == "model":
        _change_model(runtime, settings, argument, out, err)
        return runtime
    if name in {"approval", "workspace_approval", "default_approval"}:
        options = settings.options
        if options is None or settings.session_path is None or options.approval_locked:
            err.write("审批模式已由启动配置锁定\n")
            err.flush()
            return runtime
        try:
            if name == "approval":
                override = approval_override(argument)
                store = SessionStore(
                    settings.session_path, cwd=options.cwd, backend=options.session_backend
                )
                save_session_approval(options.cwd, store, override)
                settings.approval_override = override
            else:
                if name == "workspace_approval":
                    save_defaults(workspace_approval=(options.cwd, approval_override(argument)))
                else:
                    save_defaults(approval=approval_mode(argument))
                settings.defaults = ApprovalDefaults.load(
                    options.cwd, settings.defaults.global_mode
                )
        except (OSError, SessionError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        mode = settings.approval_override or settings.defaults.effective
        if running and mode != settings.approval:
            settings.pending_approval = mode
            out.write(f"approval: {mode} (待生效)\n")
        else:
            settings.pending_approval = None
            if settings.approval != mode:
                settings.approval = mode
                runtime = await _rebuild_runtime(runtime, settings)
            out.write(f"approval: {mode}\n")
        out.flush()
        return runtime
    if name == "sandbox":
        try:
            enabled = sandbox_choice(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(sandbox=enabled)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        if running:
            settings.pending_sandbox = enabled
            out.write(f"sandbox: {'开' if enabled else '关'} (待生效)\n")
            out.flush()
            return runtime
        settings.sandbox = enabled
        settings.pending_sandbox = None
        if settings.host is not None:
            settings.host.sandbox = enabled
        runtime = await _rebuild_runtime(runtime, settings)
        out.write(f"sandbox: {'开' if enabled else '关'}\n")
        out.flush()
        return runtime
    if name == "auto_title":
        try:
            enabled = auto_title_choice(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(auto_title=enabled)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        settings.auto_title = enabled
        runtime.set_auto_title_rounds(settings.auto_title_rounds if enabled else None)
        out.write(f"auto_title: {'开' if enabled else '关'}\n")
        out.flush()
        return runtime
    if name == "auto_title_rounds":
        try:
            rounds = parse_auto_title_rounds(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(auto_title_rounds=rounds)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        settings.auto_title_rounds = rounds
        if settings.auto_title:
            runtime.set_auto_title_rounds(rounds)
        out.write(f"auto_title_rounds: {rounds}\n")
        out.flush()
        return runtime
    if name == "worktree":
        try:
            mode = worktree_choice(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(worktree=mode)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        settings.worktree = mode
        out.write(f"worktree: {mode}\n")
        out.flush()
        return runtime
    if name == "auto_review":
        try:
            enabled = auto_review_choice(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(auto_review=enabled)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        settings.auto_review = enabled
        out.write(f"auto_review: {'开' if enabled else '关'}\n")
        out.flush()
        return runtime
    if name == "output_language":
        try:
            language = output_language_choice(argument)
        except ValueError as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        try:
            save_defaults(output_language=language)
        except (OSError, ValueError) as error:
            err.write(f"{error}\n")
            err.flush()
            return runtime
        settings.output_language = language
        runtime.set_output_language(language)
        out.write(f"output_language: {language}\n")
        out.flush()
        return runtime
    err.write(
        "用法: /settings [thinking <off|low|medium|high> | model <provider>/<model> | "
        f"approval {APPROVAL_USAGE} | sandbox <on|off> | auto_title <on|off> | "
        f"auto_title_rounds <1-99> | worktree {WORKTREE_USAGE} | "
        f"auto_review <on|off> | output_language <auto|zh|en>]\n"
    )
    err.flush()
    return runtime


async def _lead_command(
    raw: str, runtime: GeneralAgent, settings: _Settings, *, running: bool
) -> tuple[GeneralAgent, str]:
    action = lead_action(raw)
    options = settings.options
    if options is None or settings.session_path is None:
        raise ValueError("当前环境不支持领队")
    backend = options.session_backend
    store = LeadStore(backend.directory, backend=backend)
    if action == "mail":
        return runtime, lead_text(action, store.recent_mail(runtime.session_id or ""))
    if action == "status":
        return runtime, lead_text(action, store.snapshot())
    if action == "enter":
        if running:
            raise ValueError("请在本轮结束后切换至领队会话")
        state = store.snapshot()
        target = state.get("leader_path")
        if not isinstance(target, str):
            return runtime, lead_text("status", state)
        path = Path(target)
        if (
            path.parent.resolve() != backend.directory.resolve()
            or path.is_symlink()
            or backend.is_archived(path)
            or not backend.exists(path)
        ):
            raise ValueError("工作区领队会话不可用")
        header = SessionStore(path, cwd=options.cwd, backend=backend).header
        if header is None or header.id != state.get("leader_id"):
            raise ValueError("领队会话已变化, 请重新进入")
        if path != Path(settings.session_path):
            settings.session_path = str(path)
            runtime = await _rebuild_runtime(runtime, settings)
        return runtime, f"已进入工作区领队会话 {header.id}"
    if running and action in ("promote", "demote"):
        settings.pending_lead = action
        return runtime, "已记录, 本轮结束后切换领队身份"
    session = runtime.session
    if not session or (action == "promote" and not runtime.lead_available):
        raise ValueError("当前会话不支持升格")
    result = change_lead(session, action)
    if action in ("promote", "demote"):
        runtime.sync_lead()
    return runtime, result


async def _dispatch(
    text: str,
    runtime: Runtime,
    settings: _Settings,
    out: TextIO,
    err: TextIO,
    *,
    running: bool = False,
) -> tuple[_Dispatch, GeneralAgent]:
    """内建命令与扩展命令的分派; text 表示这不是命令, 该跑一轮."""
    if not isinstance(runtime, GeneralAgent):
        raise RuntimeError("REPL 需要 GeneralAgent")
    if text in _QUIT:
        return "quit", runtime
    if text == "/reload":
        if running:
            err.write("请在本轮结束后重新加载\n")
            err.flush()
            return "handled", runtime
        if settings.options is not None:
            profile = settings.profile or resolve_profile(
                settings.options.agent, settings.options.cwd
            )
            settings.skills = resolve_agent_skills(
                profile, settings.options.skills, cwd=settings.options.cwd
            )
        rebuilt = await _rebuild_runtime(runtime, settings)
        write_extension_errors(rebuilt, err)
        out.write("已重新加载扩展与技能\n")
        out.flush()
        return "handled", rebuilt
    if text.split(maxsplit=1)[:1] == ["/lead"]:
        try:
            runtime, result = await _lead_command(text[5:], runtime, settings, running=running)
        except (ValueError, SessionError, OSError) as error:
            err.write(f"{error}\n")
            err.flush()
        else:
            out.write(result + "\n")
            out.flush()
        return "handled", runtime
    if text.split(maxsplit=1)[:1] == ["/compact"]:
        if text != "/compact":
            err.write("用法: /compact\n")
            err.flush()
        elif running:
            err.write("请在本轮结束后压缩上下文\n")
            err.flush()
        else:
            err.write("正在生成历史摘要…\n")
            err.flush()
            out.write(await _compact_output(runtime) + "\n")
            out.flush()
        return "handled", runtime
    if text == "/help":
        out.write(_HELP)
        out.flush()
        return "handled", runtime
    if text == "/settings" or text.startswith("/settings "):
        rebuilt = await _handle_settings(text, runtime, settings, out, err, running=running)
        return "handled", rebuilt
    if text == "/commands":
        _describe_commands(runtime, out)
        return "handled", runtime
    if text == "/cmd" or text.startswith("/cmd "):
        await _run_extension_command(runtime, text, out, err)
        return "handled", runtime
    return "text", runtime


def _shows_text(event: AgentEvent) -> bool:
    """管道输入等助手出字后再读, 避免提前消费审批回答."""
    return isinstance(event, MessageUpdate) and bool(event.delta)


async def _run_turn(
    runtime: Runtime,
    text: str,
    out: TextIO,
    stderr: _TurnStderr,
    started: asyncio.Future[None],
) -> bool:
    """跑一轮并分流事件. 返回是否正常跑完; 流里按 Ctrl+C 时先中止再返回 False."""
    try:
        async for event in runtime.run(text):
            if not started.done() and _shows_text(event):
                started.set_result(None)
            _write_event(event, out, stderr)
    except KeyboardInterrupt:
        await runtime.abort()
        return False
    finally:
        # 流被中断时可能没有 MessageEnd, 思考行仍要收尾.
        stderr.close()
    return True


@dataclass(frozen=True, slots=True, kw_only=True)
class _TurnOutcome:
    """一轮跑完时 REPL 需要的状态."""

    interrupted: bool
    exit: bool
    # 已写过中止提示; 不再补 runtime.error_message.
    reported: bool


def _finished(completed: bool, *, interrupted: bool, err: TextIO) -> _TurnOutcome:
    """一轮结束时按连按两次 Ctrl+C 的语义收尾."""
    if completed:
        return _TurnOutcome(interrupted=False, exit=False, reported=False)
    if interrupted:
        return _TurnOutcome(interrupted=True, exit=True, reported=True)
    err.write("\n(已中止当前轮; 再按一次 Ctrl+C 退出)\n")
    err.flush()
    return _TurnOutcome(interrupted=True, exit=False, reported=True)


async def _supervise(
    run_task: asyncio.Task[bool],
    runtime: Runtime,
    settings: _Settings,
    pump: _InputPump,
    gate: _ConfirmGate,
    started: asyncio.Future[None],
    *,
    interrupted: bool,
    out: TextIO,
    err: TextIO,
) -> _TurnOutcome:
    """一轮运行中继续收输入: 插话, 命令, 确认回答, 中止与退出."""
    line_event: asyncio.Future[_InputEvent] | None = None
    while True:
        if line_event is not None:
            await asyncio.wait([run_task, line_event], return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.wait(
                [run_task, started, gate.wakeup], return_when=asyncio.FIRST_COMPLETED
            )
        # 一轮已经结束就先收轮: 同时到的行留给下一轮, 不丢也不当插话.
        if run_task.done():
            return _finished(run_task.result(), interrupted=interrupted, err=err)
        if line_event is None:
            line_event = pump.next_event()
            continue
        event = line_event.result()
        pump.ack()
        line_event = None
        if isinstance(event, _Eof):
            gate.enabled = False
            if gate.pending:
                gate.deny()
                await runtime.abort()
            await run_task
            return _TurnOutcome(interrupted=interrupted, exit=True, reported=False)
        if isinstance(event, _Interrupt):
            gate.deny()
            await runtime.abort()
            await run_task
            return _finished(False, interrupted=interrupted, err=err)
        text = event.text.strip()
        if (
            gate.pending
            and text not in _QUIT
            and text.split(maxsplit=1)[:1] not in (["/settings"], ["/lead"])
        ):
            gate.answer(text)
            continue
        if not text:
            continue
        action, runtime = await _dispatch(text, runtime, settings, out, err, running=True)
        if action == "quit":
            gate.deny()
            await runtime.abort()
            await run_task
            return _TurnOutcome(interrupted=interrupted, exit=True, reported=False)
        if action == "text":
            runtime.pending.follow_up.append(
                UserMessage(
                    content=text,
                    timestamp=int(datetime.now().timestamp() * 1000),
                    queue_id=new_session_id(),
                )
            )
            err.write(f"(queued) {text}\n")
            err.flush()


def _new_session_path(
    directory: Path, stamp: str, *, avoid: Path | None = None, backend: SessionBackend | None = None
) -> str:
    """时间戳加会话 id 文件名; 不覆盖旧文件, 不落到 avoid 上.

    avoid 是还没落盘的当前会话路径, 切换时不能生成同名文件.
    """
    avoid_path = None if avoid is None else avoid.resolve()
    exists = backend.exists if backend is not None else Path.exists
    while True:
        candidate = directory / f"{stamp}-{new_session_id()}.jsonl"
        if not exists(candidate) and (avoid_path is None or candidate.resolve() != avoid_path):
            return str(candidate)


def _latest_session_path(backend: SessionBackend) -> Path | None:
    candidates: list[tuple[str, float, Path]] = []
    for mtime, name, path, _ in SessionIndex(backend).primary():
        match = _STAMP_NAME.fullmatch(name)
        stamp = match.group(1) if match else datetime.fromtimestamp(mtime).strftime(_STAMP_FORMAT)
        candidates.append((stamp, mtime, path))
    return max(candidates)[2] if candidates else None


def _session_is_empty(path: Path, backend: SessionBackend, cwd: str = "") -> bool:
    """会话尚无对话消息: 文件不存在、0 字节或只有系统提示与元数据都算空."""
    if not backend.exists(path):
        return True
    try:
        session = SessionStore(path, cwd=cwd, backend=backend)
        if not session.is_empty():
            return False
        return session.header is None or session.header.id != LeadStore(backend.directory).leader_id
    except (SessionError, OSError, ValueError):
        return False


def _find_empty_session(index: SessionIndex, *, exclude: Path | None = None) -> Path | None:
    """最近的一个未归档空会话; exclude 通常是当前会话."""
    excluded = None if exclude is None else exclude.resolve()
    files = sorted(index.primary(), key=lambda item: (item[0], item[1]), reverse=True)
    for _mtime, _name, path, size in files:
        if excluded is not None and path.resolve() == excluded:
            continue
        if size == 0 or _session_is_empty(path, index.backend):
            return path
    return None


def _session_path(options: ReplOptions) -> str:
    """显式路径优先; 其次 --continue 的最近文件; 否则优先复用空会话, 没有才新建."""
    if options.session_path is not None:
        return options.session_path
    directory = options.session_backend.directory
    if options.continue_latest:
        latest = _latest_session_path(options.session_backend)
        if latest is not None:
            return str(latest)
    if not options.new_session:
        empty = _find_empty_session(SessionIndex(options.session_backend))
        if empty is not None:
            return str(empty)
    return _new_session_path(
        directory, datetime.now().strftime(_STAMP_FORMAT), backend=options.session_backend
    )


def _build_runtime(
    options: ReplOptions,
    stream: StreamFn,
    *,
    interaction: Interaction | None = None,
    stream_factory: StreamFactory | None = None,
    schedule: ScheduleService | None = None,
    im: ImService | None = None,
    profile: AgentProfile | None = None,
    resolved_skills: SkillCatalog | None = None,
    default_thinking: str | None = None,
    manual_review: bool = False,
    session: SessionStore | None = None,
) -> GeneralAgent:
    """组装领域 agent 与默认会话; 通用能力由 GeneralAgent 统一接管."""
    profile = profile if profile is not None else resolve_profile(options.agent, options.cwd)
    skills = (
        resolved_skills
        if resolved_skills is not None
        else resolve_agent_skills(profile, options.skills, cwd=options.cwd)
    )
    if session is None:
        session = SessionStore(
            _session_path(options), cwd=options.cwd, backend=options.session_backend
        )
    thinking = options.thinking
    if thinking is None and default_thinking is not None:
        thinking = session.last_thinking_level() or default_thinking
    enabled, rounds = auto_title_config()
    return build_general_agent(
        profile=profile,
        stream=stream,
        provider=options.provider,
        model=options.model,
        cwd=options.cwd,
        system=options.system,
        approval=options.approval,
        sandbox=options.sandbox,
        extensions=options.extensions,
        manual_review=manual_review,
        skills=skills,
        thinking=thinking,
        session=session,
        interaction=interaction,
        stream_factory=stream_factory,
        schedule=schedule,
        im=im,
        auto_title_rounds=rounds if enabled else None,
        output_language=output_language_config(),
    )


def live_stream_factory(
    env: Mapping[str, str] | None, timeout: float, *, require_key: bool = False
) -> StreamFactory:
    """选择时校验目标, 每次请求在工作线程重新读取模型与凭据。Web 允许无密钥启动。"""

    def create(provider: str, model: str) -> StreamFn:
        def adapter() -> StreamFn:
            source = env if env is not None else credentials_env(required=False)
            return create_stream(provider=provider, model=model, env=source, timeout=timeout)

        if require_key:
            adapter()
        else:
            find_model(find_provider(provider), model)

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            return adapter()(request)

        return ThreadedStream(stream)

    return create


async def run_repl(
    options: ReplOptions,
    *,
    stream: StreamFn | None = None,
    env: Mapping[str, str] | None = None,
    input_fn: Callable[[str], str] = input,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """跑到 EOF 或退出命令. 返回 0; 凭据与参数问题返回 2."""
    factory = options.stream_factory
    if stream is None:
        if factory is None:
            factory = live_stream_factory(env, options.timeout, require_key=True)
        try:
            stream = factory(options.provider, options.model)
        except ProviderError as error:
            err.write(f"{error}\n")
            err.flush()
            return 2

    backend, _root = scope_session_backend(options.session_backend, options.cwd)
    options = replace(options, session_backend=backend)
    session_path = _session_path(options)
    session = SessionStore(session_path, cwd=options.cwd, backend=backend)
    defaults, override = initial_approvals(
        options.cwd,
        session,
        options.approval,
        locked=options.approval_locked,
        resume=options.session_path is not None or options.continue_latest,
    )
    options = replace(options, session_path=session_path, approval=override or defaults.effective)
    enabled, rounds = auto_title_config()
    settings = _Settings(
        provider=options.provider,
        model=options.model,
        factory=factory,
        approval=options.approval,
        defaults=defaults,
        approval_override=override,
        sandbox=options.sandbox,
        session_path=session_path,
        stream=stream,
        options=options,
        auto_title=enabled,
        auto_title_rounds=rounds,
        worktree=worktree_config(),
        auto_review=auto_review_config(),
        output_language=output_language_config(),
    )
    gate = _ConfirmGate(err, options.cwd)
    profile = resolve_profile(options.agent, options.cwd)
    skills = resolve_agent_skills(profile, options.skills, cwd=options.cwd)
    host = AgentHost(
        session_backend=options.session_backend,
        profile=profile,
        provider=options.provider,
        model=options.model,
        cwd=options.cwd,
        system=options.system,
        approval=defaults.global_mode,
        approval_locked=options.approval_locked,
        sandbox=options.sandbox,
        extensions=options.extensions,
        skills=skills,
        thinking=options.thinking,
        stream_factory=factory,
    )
    settings.host = host
    settings.profile = profile
    settings.skills = skills
    settings.gate = gate
    runtime = _build_runtime(
        options,
        stream,
        interaction=gate,
        stream_factory=factory,
        schedule=host.schedule,
        im=host.im,
        profile=profile,
        resolved_skills=skills,
        session=session,
    )
    write_extension_errors(runtime, err)
    pump = _InputPump(input_fn)
    interrupted = False
    started_host = False
    if host.can_start:
        await host.start()
        host.lead_service.start()
        started_host = True
    try:
        _write_banner(out)
        while True:
            event = await pump.next_event()
            pump.ack()
            if isinstance(event, _Eof):
                break
            if isinstance(event, _Interrupt):
                if interrupted:
                    break
                interrupted = True
                err.write("\n(再按一次 Ctrl+C 退出)\n")
                err.flush()
                continue
            text = event.text.strip()
            if not text:
                continue
            action, runtime = await _dispatch(text, runtime, settings, out, err)
            if action == "quit":
                break
            if action == "handled":
                continue
            started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            if isinstance(settings.stream, ThreadedStream) and sys.stdin.isatty():
                started.set_result(None)
            stderr = _TurnStderr(err)
            run_task: asyncio.Task[bool] = asyncio.create_task(
                _run_turn(runtime, text, out, stderr, started)
            )
            outcome = await _supervise(
                run_task,
                runtime,
                settings,
                pump,
                gate,
                started,
                interrupted=interrupted,
                out=out,
                err=err,
            )
            interrupted = outcome.interrupted
            if not outcome.reported:
                stderr.finish(runtime.error_message, aborted=runtime.aborted)
            pending = await _apply_pending_runtime(runtime, settings)
            if not isinstance(pending, GeneralAgent):
                raise RuntimeError("REPL 需要 GeneralAgent")
            runtime = pending
            if settings.pending_lead is not None:
                action_name, settings.pending_lead = settings.pending_lead, None
                _, runtime = await _dispatch(f"/lead {action_name}", runtime, settings, out, err)
            if outcome.exit:
                break
    finally:
        await runtime.close()
        if started_host:
            await host.stop()
    return 0


__all__ = (
    "THINKING_LEVELS",
    "ReplOptions",
    "StreamFactory",
    "live_stream_factory",
    "repl_banner",
    "repl_prompt",
    "run_repl",
)
