"""系统提示. 按段拼装, 每条请求即时渲染.

分段的好处是运行中能只换一段. 规则变了不用重开会话, 下一条请求就是新规则.
段按名字登记, 每个段有稀疏的 order; 渲染先比 order 再比名字. 默认九段:
preamble, tools, rules, docs, addendum, project_context, skills, cwd,
output_language.
project_context 段只剩名字与 order, 正文由 Runtime 以 user 角色 system-reminder
注入, 不再进系统提示. 空段不出现, 但段名与顺序不因空段而变.

complete 段是独占段: 出现时只渲染它, 回放一条 complete SystemMessage 时先清空
此前正文与段. 扩展可以登记新段, 同名后登记覆盖先登记.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ai.message import Message, SystemMessage

from .skills.catalog import Skill, SkillCatalog


class ToolLike(Protocol):
    """工具声明面. 只取渲染系统提示真正用到的字段."""

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...


DEFAULT_PREAMBLE = (
    "You are a general-purpose agent running on the tao runtime. "
    "Use tools to read files, run commands, and search content. "
    "Inspect the current state before acting, and explain what you changed when done."
)
DEFAULT_DOCS = (
    "<docs>\n"
    "tao documentation (read only when the user asks about this agent itself, "
    "such as extensions, skills, MCP, or the session format):\n"
    "- Main documentation: docs/README.md\n"
    "- Guides: docs/providers.md, docs/deployment.md, docs/extensions.md\n"
    "- Internals: docs/internals/\n"
    "- These relative paths are relative to the repository root, not the current "
    "working directory\n"
    "- Read the relevant documentation in full before changing tao, and keep "
    "following cross-references\n"
    "</docs>"
)
# 检出里的仓库靠这两个文件认出来. 从 PyPI 装时本包不在仓库里, 只能从 cwd 往上找.
_REPO_MARKERS = ("src/agent/prompt.py", "docs/README.md")


def _repo_docs_section(cwd: str) -> str:
    """工作区在 tao 仓库内才带文档段.

    换到别的项目当通用 agent 时, tao 自己的 docs/ 是噪音, 不发.
    """
    try:
        start = Path(cwd).resolve()
    except OSError:
        return ""
    for root in (start, *start.parents):
        if all((root / marker).is_file() for marker in _REPO_MARKERS):
            return DEFAULT_DOCS
    return ""


# 每条提示都带的规则, 排在工具指引与调用方追加项之后.
_FIXED_RULES = (
    "Keep answers concise",
    "State paths clearly when handling files",
)
LEGACY_ALIGNMENT_RULE = (
    "- Before acting on a user request, restate the user's goal and the problem it solves in your "
    "own words, then proceed"
)
# 有 bash 或 PowerShell 但没有专门的文件工具时, 让它兼做文件操作.
_BASH_FILE_RULE = "Use bash for file operations such as ls, rg, and find"
FILE_TOOL_ORDER = ("read", "find", "grep", "ls")

# 技能清单前的引导句: 清单只有摘要, 正文要用 skill 工具按名字取.
_SKILLS_HINT = (
    "When a task matches a skill's description, load that skill by name with the skill tool."
)

OUTPUT_LANGUAGES = ("auto", "zh", "en")
OUTPUT_LANGUAGE_DEFAULT = "auto"
_OUTPUT_LANGUAGE_TEXT = {
    "auto": (
        "Reply in the same language as the user's latest message. "
        "If that language is unclear, reply in English."
    ),
    "zh": "Reply in Chinese.",
    "en": "Reply in English.",
}

PROJECT_CONTEXT_FILE = "AGENTS.md"
PROJECT_CONTEXT_LIMIT = 32_000
GLOBAL_CONTEXT_DIR = Path.home() / ".tao"
PROJECT_CONTEXT_KIND = "project-context"
# 没有项目上下文文件时的指纹. 注入的 removal 通知也带这个值, 便于回放识别.
PROJECT_CONTEXT_NONE_HASH = "none"
_PROJECT_CONTEXT_REMINDER = re.compile(r'^<system-reminder kind="project-context" hash="([^"]*)">')

# 默认段的稀疏 order, 留出插空位给扩展段. 与 pi 的段顺序一致.
DEFAULT_SECTION_ORDERS: dict[str, int] = {
    "preamble": -1000,
    "tools": 1000,
    "rules": 1100,
    "docs": 1200,
    "addendum": 1300,
    "project_context": 1400,
    "skills": 1500,
    "cwd": 1600,
    "output_language": 1700,
}

SECTION_ORDER = tuple(sorted(DEFAULT_SECTION_ORDERS, key=lambda name: DEFAULT_SECTION_ORDERS[name]))


@dataclass(frozen=True, slots=True, kw_only=True)
class PromptSection:
    """一个命名提示段. order 决定位置, complete 表示独占整份提示."""

    name: str
    order: int
    text: str = ""
    complete: bool = False


class SectionRegistry:
    """命名提示段的注册表. 同名后登记覆盖先登记, 最多一个 complete 段."""

    def __init__(self, sections: Iterable[PromptSection] = ()) -> None:
        self._sections: dict[str, PromptSection] = {}
        self.merge(sections)

    def register(self, section: PromptSection) -> None:
        """登记一个段. 同名覆盖旧段; 第二个不同名的 complete 段报错."""
        for name, current in self._sections.items():
            if current.complete and section.complete and name != section.name:
                raise ValueError(f"提示段只能有一个 complete: {name} 与 {section.name}")
        self._sections[section.name] = section

    def replace(self, section: PromptSection) -> None:
        """显式覆盖同名段. 语义与 register 相同, 供调用方表达意图."""
        self.register(section)

    def merge(self, sections: Iterable[PromptSection]) -> None:
        """按给定顺序合并多个段, 后出现的同名段覆盖前面的."""
        for section in sections:
            self.register(section)

    def ordered(self) -> list[PromptSection]:
        """按 order 升序, 同序按名字升序."""
        return sorted(self._sections.values(), key=lambda section: (section.order, section.name))

    def complete(self) -> PromptSection | None:
        """当前的 complete 段; 没有时为 None."""
        for section in self._sections.values():
            if section.complete:
                return section
        return None

    def orders(self) -> dict[str, int]:
        """段名到 order 的映射. 渲染持久化段时用它保留顺序."""
        return {name: section.order for name, section in self._sections.items()}

    def sections(self) -> dict[str, PromptSection]:
        """当前段表的副本."""
        return dict(self._sections)

    def render(self) -> str:
        """渲染全部非空段. 有 complete 段时只返回它的正文."""
        complete = self.complete()
        if complete is not None:
            return complete.text
        parts = [
            section.text
            for section in self.ordered()
            if section.text and section.text.strip() and not section.complete
        ]
        return "\n\n".join(parts)


def _tool_snippet(tool: ToolLike) -> str:
    """工具的一行摘要: 优先 prompt_snippet, 缺省回退 description 首行."""
    snippet = getattr(tool, "prompt_snippet", None)
    if isinstance(snippet, str) and snippet.strip():
        first = snippet.strip().splitlines()[0]
        if first:
            return first
    description = tool.description.strip()
    return description.splitlines()[0] if description else ""


def tools_section(tools: Sequence[ToolLike]) -> str:
    """工具段: 每个工具一行 `- name: 摘要`, 末尾说明还会有别的工具随会话出现."""
    if not tools:
        return ""
    lines = [f"- {tool.name}: {_tool_snippet(tool)}" for tool in tools]
    names = {tool.name for tool in tools}
    file_tools = ", ".join(name for name in FILE_TOOL_ORDER if name in names)
    if file_tools:
        lines.append(
            f"Prefer {file_tools} for file operations. Independent read-only queries can be "
            "sent as multiple tool calls in the same step so they run in parallel. "
            "When there are dependencies, wait for the previous step before calling again."
        )
    lines.append(
        "Put temporary files such as exploration scripts and probe output under ./temp/ in "
        "the workspace; create the directory when needed and do not write them to the project root."
    )
    return "\n".join(
        ("<tools>", *lines, "", "Other tools may also appear as the session continues.", "</tools>")
    )


def rules_section(tools: Sequence[ToolLike], *, extra: Sequence[str] = ()) -> str:
    """规则段: 一行一条 `- ` 列表, 按首次出现顺序去重.

    顺序对齐 pi 的 buildRules: 先按工具集补一条文件操作规则, 再按工具顺序收
    每行 prompt_guidelines, 然后调用方追加项, 最后是两条固定规则.
    """
    rules: list[str] = []
    seen: set[str] = set()

    def add(rule: str) -> None:
        normalized = rule.strip()
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        rules.append(normalized)

    names = {tool.name for tool in tools}
    if ("bash" in names or "powershell" in names) and not names.intersection(FILE_TOOL_ORDER):
        add(_BASH_FILE_RULE)
    for tool in tools:
        guidelines = getattr(tool, "prompt_guidelines", None)
        if not isinstance(guidelines, str):
            continue
        for line in guidelines.splitlines():
            add(line)
    for rule in extra:
        add(rule)
    for rule in _FIXED_RULES:
        add(rule)
    if not rules:
        return ""
    bullets = "\n".join(f"- {rule}" for rule in rules)
    return f"<rules>\n{bullets}\n</rules>"


def skills_section(catalog: SkillCatalog | None) -> str:
    if catalog is None or not catalog.model_skills:
        return ""
    lines: list[str] = []
    for skill in catalog.model_skills.values():
        description = skill.description.strip().partition("\n")[0]
        trigger = " ".join(skill.when_to_use.splitlines())
        summary = " ".join(filter(None, (description, trigger)))
        lines.append(f"- {skill.name}: {summary}" if summary else f"- {skill.name}")
    return "\n".join(("<skills>", _SKILLS_HINT, *lines, "</skills>"))


def forced_skills_section(
    catalog: SkillCatalog | None,
    names: Sequence[str] = (),
) -> str:
    """强制技能段: 选中技能的完整正文. 参数按给定顺序, 之后补 frontmatter 标记的技能.

    names 里的技能即使标了 disable-model-invocation 也会被强制加载;
    未知名字静默跳过. 没有选中项时返回空串, 八段输出不变.
    """
    if catalog is None:
        return ""
    selected: list[Skill] = []
    chosen: set[str] = set()
    for name in names:
        skill = catalog.by_name.get(name)
        if skill is not None and skill.name not in chosen:
            chosen.add(skill.name)
            selected.append(skill)
    for skill in catalog.model_skills.values():
        if skill.force_skills and skill.name not in chosen:
            chosen.add(skill.name)
            selected.append(skill)
    if not selected:
        return ""
    lines = ["<forced_skills>"]
    for skill in selected:
        lines.append(f'<skill name="{skill.name}">')
        lines.append(skill.body)
        lines.append("</skill>")
    lines.append("</forced_skills>")
    return "\n".join(lines)


def _skills_text(catalog: SkillCatalog | None, force_skills: Sequence[str]) -> str:
    """清单段与强制正文段拼在一起, 任一段为空时只留另一段."""
    listed = skills_section(catalog)
    forced = forced_skills_section(catalog, force_skills)
    return "\n\n".join(piece for piece in (listed, forced) if piece)


def cwd_section(cwd: str) -> str:
    """工作目录段: 反斜杠统一替换成正斜杠, 与 pi 的展示一致."""
    normalized = cwd.replace("\\", "/")
    return f"<cwd>{normalized}</cwd>"


def output_language_section(language: str) -> str:
    """输出语言指令段. 直接追加在系统提示末尾, 改设置后下一条请求即可生效."""
    if language not in OUTPUT_LANGUAGES:
        raise ValueError(f"output_language 应为 {' 或 '.join(OUTPUT_LANGUAGES)}")
    return f"<output_language>\n{_OUTPUT_LANGUAGE_TEXT[language]}\n</output_language>"


def _project_context_files(
    cwd: str,
    filename: str,
    global_path: Path | None,
) -> list[Path]:
    """从工作目录向上找项目上下文文件, 外加全局文件. 返回由远到近的顺序."""
    directory = Path(cwd).resolve()
    files: list[Path] = []
    for candidate_dir in (directory, *directory.parents):
        candidate = candidate_dir / filename
        if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_nlink == 1:
            files.append(candidate)
    files.reverse()
    if global_path is not None and global_path.is_file():
        resolved = global_path.resolve()
        if resolved not in {path.resolve() for path in files}:
            files.insert(0, resolved)
    return files


def load_project_context(
    cwd: str,
    *,
    filename: str = PROJECT_CONTEXT_FILE,
    limit: int = PROJECT_CONTEXT_LIMIT,
    global_path: Path | None = None,
) -> str:
    """合并全局文件与从 cwd 逐级向上的项目上下文, 超过上限截断."""
    if global_path is None:
        global_path = GLOBAL_CONTEXT_DIR / filename
    files = _project_context_files(cwd, filename, global_path)
    if not files:
        return ""
    parts: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        parts.append(f'<project_instructions path="{path}">\n{text}\n</project_instructions>')
    body = "\n\n".join(parts)
    if len(body) > limit:
        body = f"{body[:limit]}\n\n(Project context truncated: exceeds {limit} characters)"
    return f"<project_context>\n{body}\n</project_context>"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProjectContextBundle:
    """一次项目上下文读取的结果. text 是合并后的正文, hash 是它的 sha256."""

    text: str
    hash: str


def project_context_bundle(
    cwd: str,
    *,
    filename: str = PROJECT_CONTEXT_FILE,
    limit: int = PROJECT_CONTEXT_LIMIT,
    global_path: Path | None = None,
) -> ProjectContextBundle:
    """读取项目上下文并算出指纹. 文件链与截断规则完全复用 load_project_context."""
    text = load_project_context(cwd, filename=filename, limit=limit, global_path=global_path)
    return ProjectContextBundle(text=text, hash=hashlib.sha256(text.encode("utf-8")).hexdigest())


def project_context_reminder(text: str, hash_value: str) -> str:
    """把项目上下文包成 user 角色的 system-reminder, 放在本轮用户文本之前."""
    return (
        f'<system-reminder kind="{PROJECT_CONTEXT_KIND}" hash="{hash_value}">\n'
        f"{text}\n"
        "</system-reminder>"
    )


def project_context_removal() -> str:
    """项目上下文文件消失后的通知. 与正常注入同格式, 指纹固定为 none."""
    return project_context_reminder(
        "<project_context>Project context files were deleted; earlier project instructions no "
        "longer apply.</project_context>",
        PROJECT_CONTEXT_NONE_HASH,
    )


def project_context_hash(content: str) -> str | None:
    """解析一条 user 消息里的项目上下文指纹; 不是这类消息时返回 None."""
    match = _PROJECT_CONTEXT_REMINDER.match(content)
    if match is None:
        return None
    return match.group(1)


def build_default_sections(
    *,
    cwd: str,
    tools: Sequence[ToolLike],
    system: str = "",
    skills: SkillCatalog | None = None,
    force_skills: Sequence[str] = (),
    output_language: str = OUTPUT_LANGUAGE_DEFAULT,
) -> dict[str, str]:
    """默认的一段集合. 九个段名按固定顺序返回, 空段交由渲染时过滤.

    project_context 只保留段名与 order, 正文由 Runtime 注入 user 消息;
    force_skills 是本会话强制加载的技能名, 其正文拼进 skills 段.
    """
    sections: dict[str, str] = {
        "preamble": system or DEFAULT_PREAMBLE,
        "tools": tools_section(tools),
        "rules": rules_section(tools),
        "docs": _repo_docs_section(cwd),
        "addendum": "",
        "project_context": "",
        "skills": _skills_text(skills, force_skills),
        "cwd": cwd_section(cwd),
        "output_language": output_language_section(output_language),
    }
    return {name: sections[name] for name in SECTION_ORDER}


def default_section_registry() -> SectionRegistry:
    """默认段注册表: 只有八个段名与 order, 文本由 build_default_sections 提供."""
    return SectionRegistry(
        PromptSection(name=name, order=order) for name, order in DEFAULT_SECTION_ORDERS.items()
    )


@dataclass
class PromptState:
    """当前提示的各段. 渲染是纯函数, 调多少次都一样.

    orders 给出已知段的 order; 不认识的段排在全部已知段之后, 按名字升序.
    """

    sections: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    orders: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_SECTION_ORDERS))

    def _sort_key(self, name: str) -> tuple[int, int, str]:
        order = self.orders.get(name)
        if order is None:
            return (1, 0, name)
        return (0, order, name)

    def render(self) -> str:
        parts: list[str] = []
        for name in sorted(self.sections, key=self._sort_key):
            text = self.sections[name]
            if text and text.strip():
                parts.append(text)
        return "\n\n".join(parts)

    def set_section(self, name: str, text: str | None) -> None:
        """改一段. 给 None 就删掉这一段."""
        if text is None:
            self.sections.pop(name, None)
            return
        self.sections[name] = text

    def snapshot(self) -> dict[str, str]:
        return dict(self.sections)


def render_system_messages(
    messages: Sequence[Message],
    *,
    orders: Mapping[str, int] | None = None,
) -> str:
    """回放系统消息, 得到当前提示文本.

    普通 SystemMessage 的正文与段按顺序叠加. complete=True 的消息先清空此前
    正文与段, 再应用本条. orders 是已知段的 order 表, 缺省用默认八段.
    """
    parts: list[str] = []
    sections: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, SystemMessage):
            continue
        if message.complete:
            parts.clear()
            sections.clear()
        if isinstance(message.content, str):
            text = message.content
        else:
            text = "\n".join(block.text for block in message.content)
        if text.strip():
            parts.append(text)
        for name, value in (message.sections or {}).items():
            if value is None:
                sections.pop(name, None)
            else:
                sections[name] = value
    content = "\n\n".join(parts)
    state = PromptState(
        sections=sections,
        orders=DEFAULT_SECTION_ORDERS if orders is None else orders,
    )
    rendered = state.render()
    return "\n\n".join(piece for piece in (content, rendered) if piece)


__all__ = (
    "DEFAULT_DOCS",
    "DEFAULT_PREAMBLE",
    "DEFAULT_SECTION_ORDERS",
    "FILE_TOOL_ORDER",
    "GLOBAL_CONTEXT_DIR",
    "OUTPUT_LANGUAGES",
    "OUTPUT_LANGUAGE_DEFAULT",
    "PROJECT_CONTEXT_FILE",
    "PROJECT_CONTEXT_KIND",
    "PROJECT_CONTEXT_LIMIT",
    "PROJECT_CONTEXT_NONE_HASH",
    "SECTION_ORDER",
    "ProjectContextBundle",
    "PromptSection",
    "PromptState",
    "SectionRegistry",
    "build_default_sections",
    "cwd_section",
    "default_section_registry",
    "forced_skills_section",
    "load_project_context",
    "output_language_section",
    "project_context_bundle",
    "project_context_hash",
    "project_context_reminder",
    "project_context_removal",
    "render_system_messages",
    "rules_section",
    "skills_section",
    "tools_section",
)
