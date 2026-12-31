"""`tao im` 入口接线, 配置、host、Lark adapter、dispatcher、命令与交互."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from filelock import FileLock, Timeout

from agent.ask_user import Interaction
from agent.entry import MessageEntry
from agent.general import GeneralAgent
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.prompt import DEFAULT_PREAMBLE
from agent.schedule import ScheduledTask
from agent.schedule.service import SkipDelivery
from agent.session import JsonlBackend, SessionBackend, SessionStore
from agent.skills import SkillCatalog
from ai.message import AssistantMessage, JsonValue

from ..agents import resolve_agent_skills, resolve_profile
from ..commands_lead import lead_text
from ..host import AgentHost, schedule_prompt
from ..repl import StreamFactory, live_stream_factory
from ..session_layout import scope_session_backend
from ..settings import DEFAULT_APPROVAL
from .agent_runtime import ImTurnOutput, TaoImAgentHost, assistant_text, schedule_origin
from .binding import ImFirstBind
from .commands import ImCommands
from .discover import format_listings, list_chats, watch_ids
from .dispatcher import ImDispatcher, allows_delivery
from .entry_config import (
    ImEntryConfig,
    ImEntryDefaults,
    create_im_config_template,
    default_im_config_path,
    load_im_config,
    load_im_lark_config,
)
from .host import ImHost
from .intake import ImInboundEvent, ImMessageEvent
from .interaction import ImInteraction
from .lark.adapter import LarkAdapter
from .lark.card import render_card, render_lead_card
from .lark.decode import LarkCardAction
from .lark.errors import LarkApiError, LarkPlatformError, classify
from .lark.http import LarkHttp
from .lark.menu import LarkMenu, is_menu
from .lark.prompt import LarkPromptTransport
from .lark.ws import WebSocketConnector
from .model import ImDelivery, ImMessage, ImSessionRecord, ImSourceConfig, split_key

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class ImEntryOptions:
    config_path: Path | None = None
    provider: str
    model: str
    agent: str | AgentProfile = "default"
    cwd: str = "."
    system: str = ""
    approval: ApprovalMode = DEFAULT_APPROVAL
    approval_locked: bool = False
    sandbox: bool = False
    extensions: tuple[str, ...] = ()
    skills: SkillCatalog | Sequence[str | Path] | None = None
    thinking: str | None = None
    timeout: float = 60.0
    session_backend: SessionBackend = field(default_factory=JsonlBackend)
    stream_factory: StreamFactory | None = None


class ImEntry:
    def __init__(
        self,
        *,
        options: ImEntryOptions,
        config: ImEntryConfig,
        agent_host: AgentHost,
        im_host: ImHost,
        agents: TaoImAgentHost,
        adapter: LarkAdapter,
        dispatcher: ImDispatcher,
        commands: ImCommands,
        interaction: ImInteraction,
        source: ImSourceConfig,
    ) -> None:
        self.options = options
        self.config = config
        self.agent_host = agent_host
        agent_host.schedule.run_precheck = self._check_schedule
        self.im_host = im_host
        self.agents = agents
        self.adapter = adapter
        self.dispatcher = dispatcher
        self.commands = commands
        self.interaction = interaction
        self.source = source
        self._started = False
        self._replies_ready = asyncio.Event()
        self._reply_task: asyncio.Task[None] | None = None
        self._schedule_task: asyncio.Task[None] | None = None

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        await self.im_host.start()
        try:
            await self.adapter.start()
        except BaseException:
            try:
                await self.agents.dispose_all()
            finally:
                await self.im_host.stop()
            raise
        if self.source.lead_users and self.agent_host.effective_approval() != "read-only":
            self.agent_host.lead_service.changed = self._replies_ready.set
            self.agent_host.lead_service.start()
            self._replies_ready.set()
            self._reply_task = asyncio.create_task(
                self._send_lead_replies(), name="tao-im-lead-replies"
            )
        if self.agent_host.profile.schedule:
            self._schedule_task = asyncio.create_task(
                self.agent_host.schedule.run_forever(self._deliver_schedule), name="tao-im-schedule"
            )
        self._started = True

    def _lead_chat(self, leader: str, origin: str) -> str | None:
        record = self.im_host.sessions.hosted(f"im-{leader}")
        if not record or record.owner != "dispatcher" or record.output != "lark":
            return None
        trigger = ImMessage.from_payload(json.loads(origin))
        source = self.im_host.sources.get(trigger.chat.source)
        bot, chat_id = split_key(trigger.chat.key)
        if not source or not source.writable or bot != self.config.lark.bot_id:
            return None
        if not self.commands.lead_authorized(ImMessageEvent(message=trigger, source=source)):
            return None
        delivery = ImDelivery(id=trigger.key, mode="followup", trigger=trigger)
        if not allows_delivery(self.im_host.sources, record, delivery):
            return None
        return chat_id

    def _lead_text(self, leader: str, entry_id: str, notice: str | None) -> str:
        backend = self.agent_host.session_backend
        path = backend.directory / f"im-{leader}.jsonl"
        if path.is_symlink() or backend.is_archived(path) or not backend.exists(path):
            return ""
        session = SessionStore(path, cwd=self.agent_host.cwd, backend=backend)
        if not session.header or session.header.id != leader:
            return ""
        if notice is not None:
            return notice
        entry = session.get_entry(entry_id)
        if isinstance(entry, MessageEntry) and isinstance(entry.message, AssistantMessage):
            return assistant_text(entry.message)
        return ""

    async def lead_card_action(self, action: LarkCardAction) -> dict[str, JsonValue]:
        stale: dict[str, JsonValue] = {
            "toast": {"type": "warning", "content": "卡片已失效或无权操作。"}
        }
        store = self.agent_host.lead_service.store
        if not action.message_id or not action.chat_id or not action.user_id:
            return stale
        owner = store.im_card_owner(action.message_id)
        if not owner:
            return stale
        leader, origin = owner
        if (
            self._lead_chat(leader, origin) != action.chat_id
            or ImMessage.from_payload(json.loads(origin)).sender.id != action.user_id
        ):
            return stale
        if action.value == {"action": "lead_pause"}:
            if self.agent_host.effective_approval() == "read-only":
                return stale
            try:
                store.command(leader, {"action": "pause"}, card_id=action.message_id)
            except ValueError:
                return stale
            message = "已暂停派工。发送 /lead resume 恢复。"
        else:
            state = store.snapshot()
            if state["leader_id"] != leader:
                return stale
            await self.adapter.send_text(
                action.chat_id, lead_text("status", state), uuid=action.event_id
            )
            message = "已发送团队状态。"
        return {"toast": {"type": "success", "content": message}}

    async def _send_lead_reply(
        self, chat_id: str, text: str, *, uuid: str, kind: str, card_id: str
    ) -> str:
        if kind == "progress":
            card = render_lead_card(text, callbacks=self.adapter.config.callbacks)
            if card_id:
                try:
                    await self.adapter.patch_card(card_id, card)
                    return card_id
                except Exception as error:
                    if classify(error).retryable:
                        raise
            return (await self.adapter.send_card(chat_id, card, uuid=uuid)).id

        titles = {"decision": "需要你决定", "blocked": "需要你协助", "final": "领队汇报"}
        await self.adapter.send_markdown(chat_id, text, uuid=uuid, title=titles.get(kind))
        if kind == "final" and card_id:
            try:
                await self.adapter.patch_card(
                    card_id, render_card("请查看最终汇报。", title="已结束", template="green")
                )
            except (LarkApiError, LarkPlatformError) as error:
                _log.debug("领队汇报已发送, 旧进度卡片未能关闭: %s", classify(error).kind)
        return ""

    async def _drain_lead_replies(self) -> None:
        store = self.agent_host.lead_service.store
        while pending := store.pending_im_reply():
            leader, origin, entry_id, notice = pending
            chat_id = self._lead_chat(leader, origin)
            if not chat_id:
                return
            text = self._lead_text(leader, entry_id, notice)
            card_id = ""
            if text:
                info = store.im_reply_info(entry_id)
                if info is None:
                    continue
                kind, previous_card = info
                try:
                    uuid = entry_id if notice is not None else f"{leader}-{entry_id}"
                    card_id = await self._send_lead_reply(
                        chat_id, text, uuid=uuid, kind=kind, card_id=previous_card
                    )
                except Exception as error:
                    failure = classify(error)
                    if failure.retryable:
                        raise
                    _log.warning("飞书拒绝领队回复 %s: %s", entry_id, failure.kind)
            store.ack_im_reply(entry_id, card_id)

    async def _send_lead_replies(self) -> None:
        store = self.agent_host.lead_service.store
        lock = FileLock(store.directory / ".locks" / "im-replies.lock", timeout=0)
        while True:
            await self._replies_ready.wait()
            self._replies_ready.clear()
            if not store.database.exists():
                continue
            try:
                with lock:
                    await self._drain_lead_replies()
                continue
            except Timeout:
                pass
            except Exception:
                _log.exception("领队回复投递失败")
            await asyncio.sleep(self.config.host.retry_interval_ms / 1000)
            self._replies_ready.set()

    def _prepare_schedule(self, task: ScheduledTask) -> tuple[Path, str, ImDelivery]:
        path = self.agent_host.im_schedule_path(task)
        if path is None:
            raise SkipDelivery
        sessions = self.im_host.sessions
        record = sessions.hosted(path.stem)
        if record is None or record.owner != "dispatcher":
            raise SkipDelivery
        store = SessionStore(path, cwd=self.agent_host.cwd, backend=self.agent_host.session_backend)
        origin = schedule_origin(store, task.id)
        trigger = (
            sessions.admitted_trigger(record.session_id, origin)
            if isinstance(origin, str)
            else origin
        )
        if trigger is None:
            raise SkipDelivery
        delivery = ImDelivery(
            id=f"schedule:{task.id}:{task.scheduled_at}",
            mode="followup",
            trigger=trigger,
            content=schedule_prompt(task),
        )
        if not allows_delivery(self.im_host.sources, record, delivery):
            raise SkipDelivery
        return path, record.session_id, delivery

    async def _check_schedule(self, task: ScheduledTask) -> str | None:
        self._prepare_schedule(task)
        return await self.agent_host.check_schedule_command(task)

    async def _deliver_schedule(self, task: ScheduledTask) -> str:
        path, session_id, delivery = self._prepare_schedule(task)
        await self.im_host.sessions.deliver(session_id, delivery)
        return str(path)

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        await self.agent_host.lead_service.stop()
        if self._reply_task:
            self._reply_task.cancel()
            await asyncio.gather(self._reply_task, return_exceptions=True)
            self._reply_task = None
        task, self._schedule_task = self._schedule_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        try:
            await self.adapter.stop()
        finally:
            try:
                await self.agents.dispose_all()
            finally:
                await self.im_host.stop()


def _im_config_path(options: ImEntryOptions) -> tuple[Path, bool]:
    """解析配置文件路径, 同时告诉调用方是不是显式传入的.

    顺序: `--config` > `<cwd>/.tao/im/config.json` > `~/.tao/im/config.json`;
    都没时返回全局路径, 由调用方写模板.
    """
    if options.config_path is not None:
        return Path(options.config_path).expanduser(), True
    project = Path(options.cwd).expanduser().resolve() / ".tao" / "im" / "config.json"
    if project.is_file():
        return project, False
    return default_im_config_path(), False


def _entry_defaults(options: ImEntryOptions) -> ImEntryDefaults:
    return ImEntryDefaults(
        agent_preset=(
            options.agent.name if isinstance(options.agent, AgentProfile) else options.agent
        ),
        provider=options.provider,
        model=options.model,
        cwd=str(Path(options.cwd).expanduser().resolve()),
    )


def _load_entry_config(config_path: Path, defaults: ImEntryDefaults) -> ImEntryConfig:
    """加载完整配置; `bind=off` 又缺白名单时顺手指出怎么查 ID."""
    try:
        return load_im_config(config_path, defaults=defaults)
    except ValueError as error:
        if "白名单" in str(error):
            raise ValueError(
                f"{error}; 先用 tao im --discover 或 tao im --list-chats 看 ID"
            ) from error
        raise


def build_im_entry(
    options: ImEntryOptions,
    *,
    stream_factory: StreamFactory | None = None,
    http: LarkHttp | None = None,
    connector: WebSocketConnector | None = None,
    env: Mapping[str, str] | None = None,
) -> ImEntry:
    defaults = _entry_defaults(options)
    explicit_config = options.config_path is not None
    config_path, _ = _im_config_path(options)
    if not explicit_config and not config_path.is_file():
        create_im_config_template(config_path, defaults=defaults)
        fields = ["lark.app_id", "lark.app_secret"]
        if not defaults.provider.strip():
            fields.append("source.dispatch.provider")
        if not defaults.model.strip():
            fields.append("source.dispatch.model")
        raise ValueError(
            f"已创建 IM 配置模板 {config_path}; 请填写 {'、'.join(fields)} 后重新运行 tao im"
        )
    bundle = _load_entry_config(config_path, defaults)
    source = bundle.source
    dispatch = source.dispatch
    if dispatch is None:
        raise ValueError("tao im 需要 source.dispatch 配置")
    factory: StreamFactory = (
        stream_factory or options.stream_factory or live_stream_factory(env, options.timeout)
    )
    profile_cache: dict[tuple[str, str], AgentProfile] = {}
    skills_cache: dict[tuple[str, str], SkillCatalog] = {}

    def profile_for(preset: str, cwd: str) -> AgentProfile:
        key = (preset, cwd)
        cached = profile_cache.get(key)
        if cached is not None:
            return cached
        if isinstance(options.agent, AgentProfile) and preset == options.agent.name:
            profile = options.agent
        else:
            profile = resolve_profile(preset, cwd)
        profile_cache[key] = profile
        return profile

    def skills_for(profile: AgentProfile, cwd: str) -> SkillCatalog:
        key = (profile.name, cwd)
        cached = skills_cache.get(key)
        if cached is not None:
            return cached
        skills = resolve_agent_skills(profile, options.skills, cwd=cwd)
        skills_cache[key] = skills
        return skills

    base_profile = profile_for(dispatch.agent_preset, dispatch.cwd)
    base_skills = skills_for(base_profile, dispatch.cwd)
    backend, _root = scope_session_backend(options.session_backend, dispatch.cwd)
    agent_host = AgentHost(
        profile=base_profile,
        provider=dispatch.provider,
        model=dispatch.model,
        cwd=dispatch.cwd,
        system=options.system,
        approval=options.approval,
        approval_locked=options.approval_locked,
        sandbox=options.sandbox,
        extensions=options.extensions,
        skills=base_skills,
        thinking=options.thinking,
        stream_factory=factory,
        session_backend=backend,
        default_schedule_target="session",
    )

    adapter_box: list[LarkAdapter | None] = [None]
    transport = LarkPromptTransport()
    interaction = ImInteraction(transport, users=source.users)

    def runtime_factory(
        record: ImSessionRecord,
        session: SessionStore,
        channel: Interaction | None,
    ) -> GeneralAgent:
        composition = record.composition
        profile = profile_for(composition.agent_preset, composition.cwd)
        restrict = composition.restrict
        if restrict is not None:
            allow = set(restrict.allow) if restrict.allow is not None else None
            deny = set(restrict.deny or ())
            profile = replace(
                profile,
                tools=tuple(
                    tool
                    for tool in profile.tools
                    if (allow is None or tool.name in allow) and tool.name not in deny
                ),
            )
        skills = skills_for(profile, composition.cwd)
        prompt = ""
        if isinstance(record.meta, dict):
            raw_prompt = record.meta.get("prompt")
            if isinstance(raw_prompt, str):
                prompt = raw_prompt.strip()
        system_text = options.system
        if prompt:
            base_system = options.system.strip() or profile.system.strip() or DEFAULT_PREAMBLE
            system_text = f"{base_system}\n\n{prompt}"
        runtime = agent_host.build_runtime_with(
            session,
            profile=profile,
            provider=composition.provider,
            model=composition.model,
            cwd=composition.cwd,
            system=system_text,
            skills=skills,
            interaction=channel,
            use_legacy_im=False,
        )

        menu.runtimes[record.session_id] = runtime
        return runtime

    def output_factory(
        record: ImSessionRecord,
        delivery: ImDelivery,
        trigger: ImMessage | None,
    ) -> ImTurnOutput | None:
        del delivery
        if record.output != "lark" or trigger is None or not source.writable:
            return None
        adapter = adapter_box[0]
        if adapter is None:
            return None
        _, chat_id = split_key(trigger.chat.key)
        _, message_id = split_key(trigger.key)
        return adapter.stream_activity(chat_id, reply_to=message_id)

    agents = TaoImAgentHost(
        agent_host,
        runtime_factory=runtime_factory,
        interaction=interaction,
        output_factory=output_factory,
    )
    im_host = ImHost(agent_host.im_root, agents=agents, config=bundle.host)
    agents.bind_activity(im_host.activity)
    im_host.sources.provide(source)

    async def reply(event: ImMessageEvent, text: str) -> None:
        adapter = adapter_box[0]
        if adapter is None:
            raise RuntimeError("Lark adapter is not ready")
        _, chat_id = split_key(event.message.chat.key)
        _, message_id = split_key(event.message.key)
        await adapter.send_text(
            chat_id, text, reply_to=None if is_menu(event.message.content) else message_id
        )

    dispatcher = ImDispatcher(im_host.sessions)
    commands = ImCommands(
        im_host.sessions,
        reply,
        activity=im_host.activity,
        backend=agent_host.session_backend,
        read_only=agent_host.effective_approval() == "read-only",
        cancel_interaction=interaction.cancel_chat,
    )
    im_host.intake.on_message(commands.handle)

    binder: ImFirstBind | None = None
    if bundle.bind == "first" and not source.users:
        binder = ImFirstBind(
            source=source,
            registry=im_host.sources,
            config_path=config_path,
        )
        # 首次绑定前的空名单不代表允许旧队列里的所有发送者。
        im_host.sessions.hold()
        im_host.intake.hold()
        binder.start_notice()

    async def on_inbound(event: ImInboundEvent) -> None:
        if binder is not None and binder.armed:
            if is_menu(event.content) or event.sender.is_bot or not event.sender.id.strip():
                return
            await binder.bind(event.sender.id)
            interaction.set_users(binder.source.users)
            im_host.sessions.release()
            await im_host.sessions.when_recovered()
            im_host.intake.release()
        await im_host.intake.receive(event)

    async def on_action(action: LarkCardAction) -> dict[str, JsonValue]:
        if action.value in ({"action": "lead_pause"}, {"action": "lead_status"}):
            return await entry.lead_card_action(action)
        return await interaction.on_card_action(action)

    menu = LarkMenu(im_host, bundle.lark.bot_id, source.id, on_action)
    adapter = LarkAdapter(
        bundle.lark,
        on_inbound=on_inbound,
        direct_chat=menu.direct_chat,
        on_card_action=menu.on_card_action,
        http=http,
        connector=connector,
    )
    im_host.intake.on_message(partial(menu.handle, adapter))
    im_host.intake.on_message(interaction.on_message)
    im_host.intake.on_message(dispatcher.handle)
    adapter_box[0] = adapter
    transport.adapter = adapter
    entry = ImEntry(
        options=options,
        config=bundle,
        agent_host=agent_host,
        im_host=im_host,
        agents=agents,
        adapter=adapter,
        dispatcher=dispatcher,
        commands=commands,
        interaction=interaction,
        source=source,
    )
    return entry


async def run_im(
    options: ImEntryOptions,
    *,
    stream_factory: StreamFactory | None = None,
    http: LarkHttp | None = None,
    connector: WebSocketConnector | None = None,
    env: Mapping[str, str] | None = None,
    stop_event: asyncio.Event | None = None,
) -> int:
    entry = build_im_entry(
        options,
        stream_factory=stream_factory,
        http=http,
        connector=connector,
        env=env,
    )
    await entry.start()
    try:
        if stop_event is not None:
            await stop_event.wait()
        else:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
    finally:
        await entry.stop()
    return 0


async def run_im_list_chats(
    options: ImEntryOptions,
    *,
    http: LarkHttp | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """只读 lark 凭据, 打印机器人所在的群与成员 open_id."""
    config_path, explicit = _im_config_path(options)
    if not explicit and not config_path.is_file():
        create_im_config_template(config_path, defaults=_entry_defaults(options))
        raise ValueError(
            f"已创建 IM 配置模板 {config_path}; "
            "请填写 lark.app_id、lark.app_secret 后重新运行 tao im --list-chats"
        )
    lark = load_im_lark_config(config_path)
    listings = await list_chats(lark, http=http)
    out(format_listings(listings, config_path=config_path))
    return 0


async def run_im_watch(
    options: ImEntryOptions,
    *,
    http: LarkHttp | None = None,
    connector: WebSocketConnector | None = None,
    out: Callable[[str], None] = print,
    stop_event: asyncio.Event | None = None,
    once: bool = True,
) -> int:
    """只连长连接, 把首条消息的 chat_id / open_id 打印出来; 不校验白名单也不驱动 agent."""
    config_path, explicit = _im_config_path(options)
    if not explicit and not config_path.is_file():
        create_im_config_template(config_path, defaults=_entry_defaults(options))
        raise ValueError(
            f"已创建 IM 配置模板 {config_path}; "
            "请填写 lark.app_id、lark.app_secret 后重新运行 tao im --discover"
        )
    lark = load_im_lark_config(config_path)
    out("正在监听飞书消息; 在飞书里给机器人发一条消息 (私聊或群消息都行), 收到后把 ID 打印出来")
    code = await watch_ids(
        lark,
        http=http,
        connector=connector,
        out=out,
        stop_event=stop_event,
        once=once,
    )
    out(f"把 user 行的 ou_ 开头 ID 填进 {config_path} 的 source.users; chat 行是 source.chats")
    return code


__all__ = (
    "ImEntry",
    "ImEntryOptions",
    "build_im_entry",
    "run_im",
    "run_im_list_chats",
    "run_im_watch",
)
