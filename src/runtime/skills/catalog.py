"""技能目录. 从 SKILL.md 与根目录裸 .md 发现技能, 解析最简 frontmatter.

发现规则:
- 根目录列表按给定顺序加载, 默认先 ~/.agents/skills 再 cwd/.agents/skills.
- 目录含 SKILL.md 就是一个技能根, 不再往下找; 没有 SKILL.md 的根目录,
  其直属 .md 文件当技能, 同时继续进入子目录找 SKILL.md.
- .gitignore 规则跳过被忽略的目录与文件, 规则逐层叠加, 支持 ! 取反.
- 同名技能由后加载的覆盖先加载的 (项目级覆盖用户级), 覆盖记录进 errors.
- frontmatter 只认每行 key: value 与 | / > 多行值; 不支持列表与嵌套结构.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

SKILL_FILENAME = "SKILL.md"
BARE_SKILL_SUFFIX = ".md"
GITIGNORE_FILENAME = ".gitignore"
GLOBAL_SKILLS_DIR = Path.home() / ".agents" / "skills"
PROJECT_SKILLS_DIR = Path(".agents") / "skills"
# 递归时跳过的目录: 依赖与字节码目录, 与 pi 的 node_modules 规则对应.
IGNORED_DIR_NAMES = frozenset({"__pycache__", "node_modules"})
MAX_SKILL_NAME_LENGTH = 64
_FRONTMATTER_FENCE = "---"
_SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9-]+$")
_BLOCK_INDICATORS = frozenset({"|", ">", "|-", ">-", "|+", ">+"})
_TRUE_VALUES = frozenset({"true", "yes", "on", "1"})


class SkillParseError(ValueError):
    """SKILL.md 的 frontmatter 形状不对."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Skill:
    """一个技能的纯数据. body 是给模型看的完整指令."""

    name: str
    description: str
    body: str
    path: Path
    disable_model_invocation: bool = False
    allowed_tools: tuple[str, ...] = ()
    force_skills: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SkillCatalog:
    """一次加载的结果. by_name 存胜出的技能, errors 存失败与覆盖记录."""

    skills: tuple[Skill, ...]
    by_name: Mapping[str, Skill]
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _IgnoreRule:
    """一条 .gitignore 规则. pattern 已编译成相对路径的正则."""

    pattern: re.Pattern[str]
    negated: bool
    dir_only: bool


def default_skill_roots(cwd: str | Path = ".") -> tuple[Path, Path]:
    """默认技能根, 先用户级后项目级. 后出现的项目级覆盖同名用户级."""
    return GLOBAL_SKILLS_DIR, Path(cwd).resolve() / PROJECT_SKILLS_DIR


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """拆出 frontmatter 字段与正文.

    没有 frontmatter 时字段为空, 正文是全文. 开头是 --- 但没有闭合行,
    或某行不是 key: value 时抛 SkillParseError, 由加载器收进 errors.
    key 的值可以是单行文本, 也可以是以 | 或 > 开头的多行文本.
    """
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].rstrip() != _FRONTMATTER_FENCE:
        return {}, normalized.strip()

    close = -1
    for index in range(1, len(lines)):
        if lines[index].rstrip() == _FRONTMATTER_FENCE:
            close = index
            break
    if close == -1:
        raise SkillParseError("frontmatter 缺少闭合的 ---")

    fields: dict[str, str] = {}
    index = 1
    while index < close:
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if raw[:1].isspace():
            raise SkillParseError(f"frontmatter 第 {index + 1} 行: 不支持缩进或多行值")
        key, separator, value = stripped.partition(":")
        if not separator or not key.strip():
            raise SkillParseError(f"frontmatter 第 {index + 1} 行: 应为 key: value")
        key = key.strip()
        value = value.strip()
        if value in _BLOCK_INDICATORS:
            block_lines, index = _collect_block(lines, index + 1, close)
            fields[key] = _render_block(block_lines, folded=value[0] == ">")
            continue
        fields[key] = _unquote(value)
        index += 1

    body = "\n".join(lines[close + 1 :]).strip()
    return fields, body


def load_skills(
    roots: Sequence[str | Path] | None = None,
    *,
    cwd: str | Path = ".",
) -> SkillCatalog:
    """按根目录列表加载技能, 后出现的同名技能覆盖先出现的."""
    selected = (
        tuple(Path(root) for root in roots) if roots is not None else default_skill_roots(cwd)
    )
    by_name: dict[str, Skill] = {}
    errors: list[str] = []
    loaded_paths: set[Path] = set()

    for root in selected:
        for path in _find_skill_files(root, errors):
            resolved = _resolve(path)
            if resolved in loaded_paths:
                continue
            loaded_paths.add(resolved)
            skill, error = _read_skill(path)
            if error is not None:
                errors.append(error)
                continue
            if skill is None:
                continue
            previous = by_name.get(skill.name)
            if previous is not None:
                errors.append(
                    f"技能名重复: {skill.name}, 后者覆盖前者: {previous.path} -> {skill.path}"
                )
            by_name[skill.name] = skill

    skills = tuple(sorted(by_name.values(), key=lambda skill: skill.name))
    return SkillCatalog(skills=skills, by_name=dict(by_name), errors=tuple(errors))


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _collect_block(lines: list[str], start: int, close: int) -> tuple[list[str], int]:
    """读一个块值的缩进行. 遇到顶格行或 frontmatter 闭合行就停."""
    block: list[str] = []
    index = start
    while index < close:
        raw = lines[index]
        if raw.strip() and not raw[:1].isspace():
            break
        block.append(raw)
        index += 1
    return block, index


def _render_block(raw_lines: list[str], *, folded: bool) -> str:
    """把块值折成字符串. | 保留换行, > 用空格连成段, 段间空行变成换行."""
    lines = _dedent_block(raw_lines)
    if not folded:
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines)
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip():
            current.append(line.strip())
        else:
            paragraphs.append(current)
            current = []
    paragraphs.append(current)
    return "\n".join(" ".join(paragraph) for paragraph in paragraphs if paragraph)


def _dedent_block(raw_lines: list[str]) -> list[str]:
    indents = [len(line) - len(line.lstrip()) for line in raw_lines if line.strip()]
    if not indents:
        return ["" for _ in raw_lines]
    indent = min(indents)
    return [line[indent:] if line.strip() else "" for line in raw_lines]


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in _TRUE_VALUES


def _parse_tool_list(value: str) -> tuple[str, ...]:
    """allowed-tools 的两种写法: a, b 与 [a, b]. 去引号去空白."""
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    tools: list[str] = []
    for item in text.split(","):
        name = item.strip().strip("'\"")
        if name:
            tools.append(name)
    return tuple(tools)


def _validate_name(name: str) -> str | None:
    """技能名校验. 合法返回 None, 否则返回错误原因."""
    if not name:
        return "技能名不能为空"
    if len(name) > MAX_SKILL_NAME_LENGTH:
        return f"技能名过长: {len(name)} 字符, 上限 {MAX_SKILL_NAME_LENGTH}"
    if not _SKILL_NAME_PATTERN.match(name):
        return "技能名只能包含小写字母, 数字与连字符"
    if name.startswith("-") or name.endswith("-"):
        return "技能名不能以连字符开头或结尾"
    if "--" in name:
        return "技能名不能包含连续连字符"
    return None


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _find_skill_files(root: Path, errors: list[str]) -> Iterator[Path]:
    """返回根目录下所有技能文件. 根不存在时静默跳过."""
    if not root.is_dir():
        return
    yield from _walk_skill_dirs(root, errors, set(), is_root=True, scopes=())


def _walk_skill_dirs(
    directory: Path,
    errors: list[str],
    seen: set[Path],
    *,
    is_root: bool,
    scopes: tuple[tuple[Path, tuple[_IgnoreRule, ...]], ...],
) -> Iterator[Path]:
    resolved = _resolve(directory)
    if resolved in seen:
        return
    seen.add(resolved)

    rules = _ignore_rules(directory)
    local_scopes = (*scopes, (directory, rules)) if rules else scopes

    try:
        skill_file = directory / SKILL_FILENAME
        if skill_file.is_file() and not _is_ignored(skill_file, is_dir=False, scopes=local_scopes):
            yield skill_file
            return
        # SKILL.md 被忽略时按没有技能根处理, 根目录的裸 .md 仍可被发现.
        children = sorted(directory.iterdir(), key=lambda child: child.name)
    except OSError as error:
        errors.append(f"{directory}: 读不了目录: {error}")
        return

    for child in children:
        if child.name.startswith(".") or child.name in IGNORED_DIR_NAMES:
            continue
        is_directory = child.is_dir()
        if _is_ignored(child, is_dir=is_directory, scopes=local_scopes):
            continue
        if is_directory:
            yield from _walk_skill_dirs(child, errors, seen, is_root=False, scopes=local_scopes)
            continue
        if is_root and child.is_file() and child.suffix == BARE_SKILL_SUFFIX:
            yield child


def _ignore_rules(directory: Path) -> tuple[_IgnoreRule, ...]:
    """读本目录的 .gitignore. 读不了就当没有规则, 不打扰加载."""
    try:
        text = (directory / GITIGNORE_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    rules: list[_IgnoreRule] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:].strip()
        elif line.startswith("\\"):
            line = line[1:]
        if not line:
            continue
        anchored = line.startswith("/")
        if anchored:
            line = line[1:]
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        rules.append(
            _IgnoreRule(
                pattern=re.compile(_ignore_expression(line, anchored=anchored)),
                negated=negated,
                dir_only=dir_only,
            )
        )
    return tuple(rules)


def _ignore_expression(pattern: str, *, anchored: bool) -> str:
    """把 glob 规则转成相对路径的正则. 含斜杠的规则只匹配 .gitignore 所在层."""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index : index + 2] == "**":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    parts.append("(?:.*/)?")
                    index += 1
                else:
                    parts.append(".*")
                continue
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(char))
        index += 1
    prefix = "^" if anchored or "/" in pattern else "^(?:.*/)?"
    return f"{prefix}{''.join(parts)}$"


def _is_ignored(
    path: Path,
    *,
    is_dir: bool,
    scopes: Sequence[tuple[Path, Sequence[_IgnoreRule]]],
) -> bool:
    """按由浅到深的规则判断路径是否被忽略. 后匹配的规则胜出."""
    ignored = False
    for base, rules in scopes:
        try:
            relative = path.relative_to(base).as_posix()
        except ValueError:
            continue
        for rule in rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.pattern.match(relative):
                ignored = not rule.negated
    return ignored


def _read_skill(path: Path) -> tuple[Skill | None, str | None]:
    """读一个技能文件. 失败返回 (None, 错误文本), 忽略的裸 .md 返回 (None, None)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return None, f"{path}: 读不了: {error}"

    try:
        fields, body = parse_frontmatter(text)
    except SkillParseError as error:
        return None, f"{path}: {error}"

    declared = path.name == SKILL_FILENAME
    name = fields.get("name") or (path.parent.name if declared else path.stem)
    description = fields.get("description", "")
    if not declared and not description.strip():
        return None, None
    error = _validate_name(name)
    if error is not None:
        return None, f"{path}: {error}"
    return (
        Skill(
            name=name,
            description=description,
            body=body,
            path=path,
            disable_model_invocation=_parse_bool(fields.get("disable-model-invocation", "")),
            allowed_tools=_parse_tool_list(fields.get("allowed-tools", "")),
            force_skills=_parse_bool(fields.get("force-skills", "")),
        ),
        None,
    )


__all__ = (
    "GLOBAL_SKILLS_DIR",
    "PROJECT_SKILLS_DIR",
    "SKILL_FILENAME",
    "Skill",
    "SkillCatalog",
    "SkillParseError",
    "default_skill_roots",
    "load_skills",
    "parse_frontmatter",
)
