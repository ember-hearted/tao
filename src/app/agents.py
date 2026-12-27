"""领域 agent 的发现与通用 agent 的装配入口.

内置领域 agent 只有 default; 外部领域 agent 可以传文件/目录路径, 或在
工作区 .agents/agents/<名字>.py 与 ~/.agents/agents/<名字>.py 提供模块.
装配的通用能力都在 agent.general.GeneralAgent 里, 本文件只做路径解析与
选项合并.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TextIO

from agent.ask_user import Interaction
from agent.general import ConfirmTool, GeneralAgent, StreamFor
from agent.im import ImService
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile, ProfileError, load_profile
from agent.prompt import OUTPUT_LANGUAGE_DEFAULT
from agent.schedule import ScheduleService
from agent.session import SessionStore
from agent.skills import SkillCatalog
from ai.stream import StreamFn

from .profiles.default import build_profile as build_default_profile
from .skills import resolve_skills
from .worktrees import session_cwd

_BUILTIN_PROFILES: Mapping[str, Callable[[], AgentProfile]] = {
    "default": build_default_profile,
}


def resolve_profile(name: str | AgentProfile | None, cwd: str = ".") -> AgentProfile:
    """按内置名, 文件/目录路径, 或 .agents/agents/<名字>.py 找到领域声明."""
    if isinstance(name, AgentProfile):
        return name
    requested = "default" if name is None or not name.strip() else name.strip()
    builtin = _BUILTIN_PROFILES.get(requested)
    if builtin is not None:
        return builtin()
    candidate = Path(requested)
    if candidate.exists():
        return load_profile(candidate)
    if "/" not in requested and "\\" not in requested and not requested.endswith(".py"):
        search = (
            Path(cwd) / ".agents" / "agents" / f"{requested}.py",
            Path.home() / ".agents" / "agents" / f"{requested}.py",
        )
        for path in search:
            if path.is_file():
                return load_profile(path)
    known = ", ".join(sorted(_BUILTIN_PROFILES))
    raise ProfileError(f"找不到领域 agent {requested!r}; 内置: {known}; 也可以给文件或目录路径")


def resolve_agent_skills(
    profile: AgentProfile,
    cli_skills: SkillCatalog | Sequence[str | Path] | None,
    *,
    cwd: str,
) -> SkillCatalog:
    """命令行显式 --skills 优先; 否则用 profile 自带的技能根; 都没有走默认根."""
    if cli_skills is not None:
        return resolve_skills(cli_skills, cwd=cwd)
    return resolve_skills(profile.skills, cwd=cwd)


def builtin_extensions_dir() -> Path:
    """内置扩展目录; 随 app 包一起发布, 总是最先加载."""
    return Path(__file__).resolve().parent / "extensions"


def global_extensions_dir() -> Path:
    """用户级扩展目录; 每次调用时取当前用户目录."""
    return Path.home() / ".tao" / "extensions"


def project_extensions_dir(cwd: str) -> Path:
    """项目级扩展目录; 根取自会话工作目录, 不读进程 cwd."""
    from ai.path import PathContext

    return Path(PathContext.from_cwd(cwd).root) / ".tao" / "extensions"


def merge_extension_dirs(
    cli_extensions: Sequence[str], profile: AgentProfile, *, cwd: str = "."
) -> tuple[str, ...]:
    """内置目录、命令行、profile、全局 ~/.tao/extensions、项目 <cwd>/.tao/extensions.

    按这个顺序收集; 同一解析路径只保留第一次出现. 内置目录排在最前, 重名时
    内置扩展先注册因此胜出. 不存在的全局或项目目录跳过.
    """
    merged: list[str] = []
    seen: set[str] = set()

    def add(item: str, *, must_exist: bool) -> None:
        path = Path(item)
        key = str(path.expanduser().resolve()) if path.exists() else str(path)
        if must_exist and not path.is_dir():
            return
        if key in seen or item in merged:
            return
        seen.add(key)
        merged.append(item)

    add(str(builtin_extensions_dir()), must_exist=False)
    for item in (*cli_extensions, *(str(path) for path in profile.extensions)):
        add(item, must_exist=False)
    add(str(global_extensions_dir()), must_exist=True)
    add(str(project_extensions_dir(cwd)), must_exist=True)
    return tuple(merged)


def write_extension_errors(agent: GeneralAgent, err: TextIO) -> None:
    """把扩展加载失败逐条写到 err; 没有扩展注册表时什么也不写."""
    registry = agent.extensions
    if registry is None:
        return
    for error in registry.errors:
        err.write(f"[extension] {error.path}: {error.error}\n")
    err.flush()


def build_general_agent(
    *,
    profile: AgentProfile,
    stream: StreamFn,
    provider: str,
    model: str,
    cwd: str,
    system: str = "",
    approval: ApprovalMode = "ask",
    extensions: Sequence[str] = (),
    manual_review: bool = False,
    skills: SkillCatalog | Sequence[str | Path] | None = None,
    thinking: str | None = None,
    session: SessionStore | None = None,
    confirm: ConfirmTool | None = None,
    interaction: Interaction | None = None,
    stream_factory: StreamFor | None = None,
    schedule: ScheduleService | None = None,
    im: ImService | None = None,
    sandbox: bool = False,
    auto_title_rounds: int | None = None,
    output_language: str = OUTPUT_LANGUAGE_DEFAULT,
) -> GeneralAgent:
    from agent.permissions import Permissions
    from workspace.sandbox import sandbox_from_flag

    if session is not None:
        cwd = session.cwd = session_cwd(cwd, session)
    directories = merge_extension_dirs(extensions, profile, cwd=cwd)
    if manual_review:
        directories = (str(builtin_extensions_dir() / "web"), *directories[1:])
    return GeneralAgent(
        profile=profile,
        stream=stream,
        provider=provider,
        model=model,
        cwd=cwd,
        session=session,
        permissions=Permissions(mode=approval),
        sandbox=sandbox_from_flag(sandbox, cwd=cwd),
        thinking_level=thinking,
        system=system,
        extensions=directories,
        skills=skills,
        confirm=confirm,
        interaction=interaction,
        stream_factory=stream_factory,
        schedule=schedule,
        im=im,
        auto_title_rounds=auto_title_rounds,
        output_language=output_language,
    )


__all__ = (
    "build_general_agent",
    "builtin_extensions_dir",
    "global_extensions_dir",
    "merge_extension_dirs",
    "project_extensions_dir",
    "resolve_agent_skills",
    "resolve_profile",
    "write_extension_errors",
)
