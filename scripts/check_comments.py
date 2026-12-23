"""源码注释卫生检查。

扫描 src/ 下的 .py、.js、.css:
1. 禁止纯装饰分隔注释, 例如 `# ====`, `// ----`, `/* **** */`。
2. 非空行不少于 30 的文件, 纯注释行占比不得超过 20%。

Python 用 tokenize 识别注释, 文档字符串和普通字符串不会被算成注释。
shebang 与工具指令 (`# noqa`、`# pyright:`、`# type:`、`# pragma:`、`/* eslint`)
不计入注释密度。

跑法:

    uv run python scripts/check_comments.py

退出码 0 表示全过; 1 表示有错误, 错误清单输出到 stderr。
"""

from __future__ import annotations

import io
import re
import sys
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT_NAME = "src"
SCAN_SUFFIXES: frozenset[str] = frozenset({".py", ".js", ".css"})
MIN_NONEMPTY_LINES = 30
MAX_COMMENT_DENSITY = 0.20

_DIVIDER_RUN = re.compile(r"([=\-*~])\1{3,}")
_PY_DIRECTIVE_PREFIXES: tuple[str, ...] = ("noqa", "pyright:", "type:", "pragma:")
_SKIP_TOKEN_TYPES: frozenset[int] = frozenset(
    {
        tokenize.NEWLINE,
        tokenize.NL,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
)


def _display(path: Path, root: Path) -> str:
    """显示相对 root 的路径, root 外的路径原样返回。"""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _comment_body(text: str) -> str:
    """去掉注释标记, 留下注释正文。"""
    stripped = text.strip()
    if stripped.startswith("/*") and stripped.endswith("*/") and len(stripped) >= 4:
        stripped = stripped[2:-2]
    elif stripped.startswith("/*"):
        stripped = stripped[2:]
    elif stripped.endswith("*/"):
        stripped = stripped[:-2]
    elif stripped.startswith("//"):
        stripped = stripped[2:]
    elif stripped.startswith("#") or stripped.startswith("*"):
        stripped = stripped[1:]
    return stripped.strip()


def _is_divider_comment(text: str) -> bool:
    """纯分隔注释: 正文只有空白和分隔符, 且含 4 个及以上重复分隔符。"""
    body = _comment_body(text)
    if not body:
        return False
    if any(char not in "=-*~ \t" for char in body):
        return False
    return _DIVIDER_RUN.search(body) is not None


def _is_exempt_comment(text: str, suffix: str) -> bool:
    """shebang 与工具指令不计入注释密度。"""
    stripped = text.strip()
    if stripped.startswith("#!"):
        return True
    if suffix == ".py" and stripped.startswith("#"):
        rest = stripped[1:].lstrip()
        return rest.startswith(_PY_DIRECTIVE_PREFIXES)
    body = _comment_body(stripped).lstrip()
    return body.lower().startswith("eslint")


def _nonempty_line_count(lines: list[str]) -> int:
    return sum(1 for line in lines if line.strip())


def _python_comment_map(source: str) -> dict[int, str]:
    """返回纯注释行: 行号 -> 注释文本。字符串和文档字符串不会出现在这里。"""
    comments: dict[int, str] = {}
    tokens_by_line: dict[int, list[tokenize.TokenInfo]] = {}
    reader = io.StringIO(source).readline
    for token in tokenize.generate_tokens(reader):
        if token.type in _SKIP_TOKEN_TYPES:
            continue
        tokens_by_line.setdefault(token.start[0], []).append(token)
        if token.type == tokenize.COMMENT:
            comments[token.start[0]] = token.string
    pure: dict[int, str] = {}
    for lineno, comment in comments.items():
        line_tokens = tokens_by_line.get(lineno, [])
        if line_tokens and all(token.type == tokenize.COMMENT for token in line_tokens):
            pure[lineno] = comment
    return pure


def _regex_can_start(prev_significant: str) -> bool:
    """JS 里 `/` 更像正则而不是除号的位置。"""
    return prev_significant == "" or prev_significant in set("([{=,:;!&|?~^%*+-<>")


def _scan_c_like_comments(source: str, *, line_comments: bool) -> dict[int, str]:
    """扫描 JS/CSS 注释, 跳过字符串、模板字面量与 JS 正则。返回纯注释行。"""
    lines = source.splitlines()
    saw_code = [False] * (len(lines) + 1)
    saw_comment = [False] * (len(lines) + 1)
    lineno = 1
    i = 0
    n = len(source)
    state = "code"
    regex_can_start = True

    def mark_code() -> None:
        if 0 < lineno < len(saw_code):
            saw_code[lineno] = True

    def mark_comment() -> None:
        if 0 < lineno < len(saw_comment):
            saw_comment[lineno] = True

    while i < n:
        char = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if char == "\n":
            lineno += 1
            i += 1
            if state in {"'", '"'}:
                state = "code"
            continue
        if state == "block":
            mark_comment()
            if char == "*" and nxt == "/":
                state = "code"
                i += 2
                continue
            i += 1
            continue
        if state in {"'", '"', "`"}:
            mark_code()
            if char == "\\":
                i += 2
                continue
            if char == state:
                state = "code"
            i += 1
            continue
        if state == "regex":
            mark_code()
            if char == "\\":
                i += 2
                continue
            if char == "[":
                state = "regex_class"
                i += 1
                continue
            if char == "/":
                state = "code"
                regex_can_start = False
            i += 1
            continue
        if state == "regex_class":
            mark_code()
            if char == "\\":
                i += 2
                continue
            if char == "]":
                state = "regex"
            i += 1
            continue
        # code
        if char in " \t\r":
            i += 1
            continue
        if line_comments and char == "/" and nxt == "/":
            mark_comment()
            end = source.find("\n", i)
            i = n if end < 0 else end
            continue
        if char == "/" and nxt == "*":
            mark_comment()
            state = "block"
            i += 2
            continue
        if line_comments and char == "/" and regex_can_start:
            mark_code()
            state = "regex"
            i += 1
            continue
        if char in {"'", '"', "`"}:
            mark_code()
            state = char
            regex_can_start = False
            i += 1
            continue
        mark_code()
        regex_can_start = _regex_can_start(char)
        i += 1

    if state == "block":
        mark_comment()

    pure: dict[int, str] = {}
    for index, line in enumerate(lines, start=1):
        if line.strip() and saw_comment[index] and not saw_code[index]:
            pure[index] = line.strip()
    return pure


def _pure_comment_lines(path: Path, source: str) -> dict[int, str]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _python_comment_map(source)
    return _scan_c_like_comments(source, line_comments=suffix == ".js")


def check_file(path: Path, root: Path) -> list[str]:
    """检查单个源文件, 返回错误清单。"""
    rel = _display(path, root)
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    suffix = path.suffix.lower()
    try:
        pure_comments = _pure_comment_lines(path, source)
    except tokenize.TokenError as exc:
        return [f"{rel} 无法 tokenize: {exc}"]

    errors: list[str] = []
    for lineno, text in sorted(pure_comments.items()):
        line = lines[lineno - 1] if 0 < lineno <= len(lines) else text
        candidate = text if text.strip() else line
        if _is_divider_comment(candidate) or _is_divider_comment(line):
            errors.append(f"{rel}:{lineno} 装饰分隔注释: {line.strip()}")

    nonempty = _nonempty_line_count(lines)
    if nonempty < MIN_NONEMPTY_LINES:
        return errors

    counted = 0
    for lineno, text in pure_comments.items():
        line = lines[lineno - 1] if 0 < lineno <= len(lines) else text
        candidate = text if text.strip() else line
        if _is_exempt_comment(candidate, suffix) or _is_exempt_comment(line, suffix):
            continue
        counted += 1
    density = counted / nonempty
    if density > MAX_COMMENT_DENSITY:
        percent = f"{density:.1%}"
        cap = f"{MAX_COMMENT_DENSITY:.0%}"
        errors.append(f"{rel} 注释密度 {percent} ({counted}/{nonempty}) 超过上限 {cap}")
    return errors


def _iter_source_files(root: Path) -> list[Path]:
    src = root / SRC_ROOT_NAME
    if not src.is_dir():
        return []
    files = [
        path
        for path in sorted(src.rglob("*"))
        if path.is_file() and path.suffix.lower() in SCAN_SUFFIXES
    ]
    return files


def check_repo(root: Path = REPO_ROOT) -> list[str]:
    """检查一个仓库根下的 src/, 返回错误清单; 空清单表示全过。"""
    errors: list[str] = []
    for path in _iter_source_files(root):
        errors.extend(check_file(path, root))
    return errors


def main() -> int:
    """命令行入口: 打印错误清单并返回退出码。"""
    errors = check_repo(REPO_ROOT)
    if errors:
        print(f"comments-check 失败 ({len(errors)} 项):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("comments-check: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
