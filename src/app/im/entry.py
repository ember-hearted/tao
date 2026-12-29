"""`tao im` 入口接线, 配置、host、Lark adapter、dispatcher、命令与交互."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent.ask_user import Interaction
from agent.general import GeneralAgent
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.prompt import DEFAULT_PREAMBLE
from agent.session import JsonlBackend, SessionBackend, SessionStore
from agent.skills import SkillCatalog

from ..agents import resolve_agent_skills, resolve_profile
from ..host import AgentHost
from ..repl import StreamFactory, live_stream_factory
from ..session_layout import scope_session_backend
from .agent_runtime import ImTurnOutput, TaoImAgentHost
from .commands import ImCommands
from .dispatcher import ImDispatcher
from .entry_config import (
    ImEntryConfig,
    ImEntryDefaults,
    create_im_config_template,
    load_im_config,
)
from .host import ImHost
from .intake import ImMessageEvent
from .interaction import ImInteraction
from .lark.adapter import LarkAdapter
from .lark.http import LarkHttp
from .lark.prompt import LarkPromptTransport
from .lark.ws import WebSocketConnector
from .model import ImDelivery, ImMessage, ImSessionRecord, ImSourceConfig, split_key


@dataclass(frozen=True, slots=True, kw_only=True)
class ImEntryOptions:
    config_path: Path | None = None
    provider: str
    model: str
    agent: str | AgentProfile = "default"
    cwd: str = "."
    system: str = ""
    approval: ApprovalMode = "ask"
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
        self.im_host = im_host
        self.agents = agents
        self.adapter = adapter
        self.dispatcher = dispatcher
        self.commands = commands
        self.interaction = interaction
        self.source = source
        self._started = False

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
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            await self.adapter.stop()
        finally:
            try:
                await self.agents.dispose_all()
            finally:
                await self.im_host.stop()


def build_im_entry(
    options: ImEntryOptions,
    *,
    stream_factory: StreamFactory | None = None,
    http: LarkHttp | None = None,
    connector: WebSocketConnector | None = None,
    env: Mapping[str, str] | None = None,
) -> ImEntry:
    base_cwd = str(Path(options.cwd).expanduser().resolve())
    defaults = ImEntryDefaults(
        agent_preset=(
            options.agent.name if isinstance(options.agent, AgentProfile) else options.agent
        ),
        provider=options.provider,
        model=options.model,
        cwd=base_cwd,
    )
    explicit_config = options.config_path is not None
    config_path = (
        Path(options.config_path).expanduser()
        if options.config_path is not None
        else Path(base_cwd) / ".tao" / "im" / "config.json"
    )
    if not explicit_config and not config_path.is_file():
        create_im_config_template(config_path, defaults=defaults)
        fields = ["lark.app_id", "lark.app_secret", "source.users 或 source.chats"]
        if not defaults.provider.strip():
            fields.append("source.dispatch.provider")
        if not defaults.model.strip():
            fields.append("source.dispatch.model")
        raise ValueError(
            f"已创建 IM 配置模板 {config_path}; 请填写 {'、'.join(fields)} 后重新运行 tao im"
        )
    bundle = load_im_config(config_path, defaults=defaults)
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
        sandbox=options.sandbox,
        extensions=options.extensions,
        skills=base_skills,
        thinking=options.thinking,
        stream_factory=factory,
        session_backend=backend,
    )

    adapter_box: list[LarkAdapter | None] = [None]
    transport = LarkPromptTransport()
    interaction = ImInteraction(transport)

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
        return agent_host.build_runtime_with(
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
    root = Path(dispatch.cwd).resolve() / ".tao" / "im"
    im_host = ImHost(root, agents=agents, config=bundle.host)
    agents.bind_activity(im_host.activity)
    im_host.sources.provide(source)

    async def reply(event: ImMessageEvent, text: str) -> None:
        adapter = adapter_box[0]
        if adapter is None:
            raise RuntimeError("Lark adapter is not ready")
        _, chat_id = split_key(event.message.chat.key)
        _, message_id = split_key(event.message.key)
        await adapter.send_text(chat_id, text, reply_to=message_id)

    dispatcher = ImDispatcher(im_host.sessions)
    commands = ImCommands(
        im_host.sessions,
        reply,
        activity=im_host.activity,
        cancel_interaction=interaction.cancel_chat,
    )
    im_host.intake.on_message(commands.handle)
    im_host.intake.on_message(interaction.on_message)
    im_host.intake.on_message(dispatcher.handle)

    adapter = LarkAdapter(
        bundle.lark,
        on_inbound=im_host.intake.receive,
        on_card_action=interaction.on_card_action,
        http=http,
        connector=connector,
    )
    adapter_box[0] = adapter
    transport.adapter = adapter
    return ImEntry(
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


__all__ = ("ImEntry", "ImEntryOptions", "build_im_entry", "run_im")
