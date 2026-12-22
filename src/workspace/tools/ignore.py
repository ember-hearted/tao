"""`.gitignore` 解析与安全遍历底座. find/grep 共用, 不引第三方依赖.

实现的规则子集与 git/fd 对齐:
- 空行与 `#` 注释跳过; 行首 `\\#` 与 `\\!` 是转义的字面量.
- `!` 开头取反; 末尾 `/` 只匹配目录; 含 `/` 的规则锚定在 .gitignore 所在目录,
  其余规则按名字在任意深度匹配.
- `*` 不跨目录, `?` 匹配单个非斜杠字符, `[...]` 字符类, `**` 可以跨目录.
- 嵌套 .gitignore 逐层叠加: 外层先判, 内层后判, 后匹配的规则胜出.
- 遍历时永远跳过 `.git` 目录; 被忽略的目录直接剪枝, 不再下探.

与 git 的差异: 被忽略目录里的 `!` 规则救不回文件(遍历时已剪枝, 这一点与 git
一致); 规则匹配按字面大小写敏感, 不推断 core.ignoreCase.
与 fd 的差异: 只在搜索根及其子目录里找 .gitignore, 不读父目录、`.ignore` 与
全局忽略规则; 结果按名字序深度优先, 不跟随符号链接.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from .access import FileAccess

GITIGNORE_FILENAME = ".gitignore"
# rg 与 fd 都无条件跳过版本库元数据目录, 这里的遍历也一样.
ALWAYS_SKIP_DIR_NAMES = frozenset({".git"})
# 通配符以外的普通字符都要转义, 只留这几个位置读成语法.
_CLASS_SPECIAL_CHARS = frozenset({"[", "]", "\\", "^", "!"})


class WalkAborted(Exception):
    """遍历被中止信号打断. 工具把它转成中止错误结果."""


@dataclass(frozen=True, slots=True)
class IgnoreRule:
    """一条 .gitignore 规则. regex 匹配相对 .gitignore 所在目录的 posix 路径."""

    regex: re.Pattern[str]
    negated: bool = False
    dir_only: bool = False


@dataclass(frozen=True, slots=True)
class IgnoreLayer:
    """一个目录里的 .gitignore. 规则只在这个子树里生效."""

    base: str
    rules: tuple[IgnoreRule, ...]


def parse_gitignore(text: str) -> tuple[IgnoreRule, ...]:
    """把一段 .gitignore 文本解析成规则. 行序即优先级, 后面的规则覆盖前面的."""
    rules: list[IgnoreRule] = []
    for raw in text.splitlines():
        line = raw.rstrip(" ")
        if not line or line.startswith("#"):
            continue
        # \# 与 \! 是转义的字面量, 不当作注释或取反.
        escaped = line.startswith("\\")
        if escaped:
            line = line[1:]
        negated = not escaped and line.startswith("!")
        if negated:
            line = line[1:]
        anchored = line.startswith("/")
        if anchored:
            line = line[1:]
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        prefix = "^" if anchored or "/" in line else "^(?:.*/)?"
        rules.append(
            IgnoreRule(
                regex=re.compile(prefix + _glob_expression(line) + "$"),
                negated=negated,
                dir_only=dir_only,
            )
        )
    return tuple(rules)


def load_ignore_layer(directory: str, access: FileAccess | None = None) -> IgnoreLayer:
    """读一个目录的 .gitignore. 没有或读不了就是空规则, 不打扰遍历."""
    base = os.path.abspath(directory)
    if access and not access.allows(os.path.join(base, GITIGNORE_FILENAME)):
        return IgnoreLayer(base=base, rules=())
    try:
        text = Path(base, GITIGNORE_FILENAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return IgnoreLayer(base=base, rules=())
    return IgnoreLayer(base=base, rules=parse_gitignore(text))


def is_ignored(path: str, *, is_dir: bool, layers: Sequence[IgnoreLayer]) -> bool:
    """按由浅到深的层判断绝对路径是否被忽略. 后匹配的规则胜出."""
    posix = Path(os.path.abspath(path)).as_posix()
    ignored = False
    for layer in layers:
        base = Path(layer.base).as_posix().rstrip("/") + "/"
        if not posix.startswith(base):
            continue
        relative = posix[len(base) :]
        for rule in layer.rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.match(relative):
                ignored = not rule.negated
    return ignored


def check_abort(signal: object | None) -> None:
    """中止信号到了就抛 WalkAborted. 工具在长遍历里每个目录项前调一次."""
    if signal is not None and getattr(signal, "aborted", False):
        raise WalkAborted("Operation aborted")


def iter_files(
    root: str, *, signal: object | None = None, access: FileAccess | None = None
) -> Iterator[str]:
    """按名字序深度优先列出 root 下的文件绝对路径.

    每进一层读该层的 .gitignore, 出层丢弃; `.git` 与被忽略的目录不下探;
    不跟随符号链接. 中止信号在每个目录项前检查, 打断时抛 WalkAborted.
    """
    base = os.path.realpath(root)
    access = access or FileAccess(base)
    layers: list[IgnoreLayer] = [load_ignore_layer(base, access)]
    # 显式栈而不是递归, 深目录不会撞 Python 的递归上限.
    stack: list[tuple[str, list[str], int]] = [(base, _list_names(base), 0)]
    while stack:
        directory, names, index = stack[-1]
        if index >= len(names):
            stack.pop()
            layers.pop()
            continue
        stack[-1] = (directory, names, index + 1)
        check_abort(signal)
        name = names[index]
        path = os.path.join(directory, name)
        if not access.allows(path):
            continue
        if os.path.isdir(path):
            if name in ALWAYS_SKIP_DIR_NAMES or is_ignored(path, is_dir=True, layers=layers):
                continue
            layers.append(load_ignore_layer(path, access))
            stack.append((path, _list_names(path), 0))
            continue
        if not os.path.isfile(path):
            continue
        if is_ignored(path, is_dir=False, layers=layers):
            continue
        yield path


def compile_glob(pattern: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    """把工具用的 glob 编译成匹配相对 posix 路径的正则.

    含 `/` 的模式锚定在搜索根, 匹配整条相对路径; 不含 `/` 的模式按名字在任意
    深度匹配. 前导 `./` 去掉; Windows 上反斜杠当分隔符(与 pi 一致).
    """
    normalized = pattern.replace("\\", "/") if os.name == "nt" else pattern
    normalized = re.sub(r"^(?:\./)+", "", normalized)
    anchored = "/" in normalized
    if normalized.startswith("/"):
        normalized = normalized[1:]
        anchored = True
    # 末尾斜杠只表达"这是目录", 文件匹配里去掉它才有意义.
    stripped = normalized.rstrip("/")
    if stripped:
        normalized = stripped
    prefix = "^" if anchored else "^(?:.*/)?"
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(prefix + _glob_expression(normalized) + "$", flags)


def _list_names(directory: str) -> list[str]:
    try:
        return sorted(os.listdir(directory))
    except OSError:
        # 读不了的目录当空目录处理, 与 fd 跳过读不了的位置一致.
        return []


def _glob_expression(pattern: str) -> str:
    """把 glob 主体转成正则片段. `*` 不跨斜杠, `**` 跨目录."""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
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
        elif char == "[":
            expression, index = _character_class(pattern, index)
            parts.append(expression)
            continue
        elif char == "\\" and index + 1 < len(pattern):
            index += 1
            parts.append(re.escape(pattern[index]))
        else:
            parts.append(re.escape(char))
        index += 1
    return "".join(parts)


def _character_class(pattern: str, start: int) -> tuple[str, int]:
    """把 `[...]` 转成等价正则. 没有闭合方括号时按字面量 `[` 处理."""
    end = start + 1
    if end < len(pattern) and pattern[end] in "!^":
        end += 1
    if end < len(pattern) and pattern[end] == "]":
        end += 1
    while end < len(pattern) and pattern[end] != "]":
        end += 1
    if end >= len(pattern):
        return re.escape("["), start + 1
    inner = pattern[start + 1 : end]
    negated = inner.startswith(("!", "^"))
    if negated:
        inner = inner[1:]
    escaped = "".join("\\" + char if char in _CLASS_SPECIAL_CHARS else char for char in inner)
    return ("[^" if negated else "[") + escaped + "]", end + 1


__all__ = (
    "ALWAYS_SKIP_DIR_NAMES",
    "GITIGNORE_FILENAME",
    "IgnoreLayer",
    "IgnoreRule",
    "WalkAborted",
    "check_abort",
    "compile_glob",
    "is_ignored",
    "iter_files",
    "load_ignore_layer",
    "parse_gitignore",
)
