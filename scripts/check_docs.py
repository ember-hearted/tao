"""文档一致性检查。

检查五件事:
1. 根目录白名单文档与 docs/**/*.md 里的本地链接指向存在的文件, 锚点也存在。
2. 说明文档不写死测试通过数和覆盖率。
3. 仓库里的 .md 必须落在 ALLOWED_MARKDOWN_FILES 白名单内。
4. README.md 与 AGENTS.md 不超过入口文档行数上限。
5. 说明文档里不使用手机端不渲染的 Mermaid 图。

跑法:

    uv run python scripts/check_docs.py

退出码 0 表示全过; 1 表示有错误, 错误清单输出到 stderr。
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

# 当前仓库允许存在的 markdown。新增说明文件要先改这份名单。
ALLOWED_MARKDOWN_FILES: frozenset[str] = frozenset(
    {
        ".github/pull_request_template.md",
        "AGENTS.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "PERSONAL.md",
        "README.md",
        "SECURITY.md",
        "docs/README.md",
        "docs/deployment.md",
        "docs/extensions.md",
        "docs/internals/ask-user.md",
        "docs/internals/out-of-scope.md",
        "docs/providers.md",
    }
)

# 入口文档行数上限, 按 splitlines() 计。
ENTRY_DOC_LINE_CAPS: dict[str, int] = {
    "README.md": 150,
    "AGENTS.md": 100,
}

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        "dist",
        "build",
        "htmlcov",
        ".tao",
    }
)

# 当前门禁数字只放在根 AGENTS.md; 其他地方出现就报错。
_STATUS_FILES: tuple[str, ...] = (
    "README.md",
    "docs/README.md",
    "docs/providers.md",
)
_GATE_NUMBER = re.compile(r"\d+\s+passed|覆盖率\s*\d+(?:\.\d+)?\s*%")

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_MERMAID_FENCE = re.compile(
    r"(?m)^[ \t]*(?:`{3,}|~{3,})[ \t]*mermaid(?:[ \t]|$)",
    re.IGNORECASE,
)
_MD_LINK = re.compile(r"!?\[[^\]]*]\(([^)]+)\)")
_HTML_REF = re.compile(
    r"""<(?:img|a)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_HTML_ID = re.compile(r"""\bid\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)
# GitHub 标题锚点会去掉的标点; 保留字母、数字、下划线、连字符、空白与 CJK。
_SLUG_STRIP = re.compile(r"[^\w\s-]", re.UNICODE)


def _display(path: Path, root: Path) -> str:
    """显示相对 root 的路径, root 外的路径原样返回。"""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _strip_fences(text: str) -> str:
    """去掉围栏代码块, 避免把示例里的链接当成文档引用。"""
    return _FENCE.sub("", text)


def _markdown_files(root: Path) -> list[Path]:
    """需要检查本地链接的说明文件。"""
    files = [root / rel for rel in sorted(ALLOWED_MARKDOWN_FILES) if "/" not in rel]
    docs = root / "docs"
    if docs.is_dir():
        files.extend(sorted(docs.rglob("*.md")))
    return [path for path in files if path.is_file()]


def _split_target(raw: str) -> tuple[str, str]:
    """拆出路径与锚点; 丢掉可选 title。"""
    token = raw.strip()
    if token.startswith("<") and ">" in token:
        token = token[1 : token.index(">")]
    else:
        token = token.split()[0] if token else ""
    token = unquote(token)
    if "#" in token:
        path, anchor = token.split("#", 1)
        return path, anchor
    return token, ""


def _github_slug(heading: str) -> str:
    """按 GitHub 标题锚点规则生成 slug。"""
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"[`*_~]", "", text)
    text = text.strip().lower()
    text = _SLUG_STRIP.sub("", text)
    return re.sub(r"\s+", "-", text)


def _anchors(path: Path) -> set[str]:
    """收集 markdown 标题与 HTML id, 重复标题按 GitHub 规则加后缀。"""
    if path.suffix.lower() != ".md" or not path.is_file():
        return set()
    text = path.read_text(encoding="utf-8")
    counts: Counter[str] = Counter()
    found: set[str] = set()
    for match in _HEADING.finditer(text):
        slug = _github_slug(match.group(2))
        if not slug:
            continue
        index = counts[slug]
        counts[slug] += 1
        found.add(slug if index == 0 else f"{slug}-{index}")
    found.update(_HTML_ID.findall(text))
    return found


def _iter_targets(text: str) -> list[str]:
    """取出 markdown 链接与 HTML src/href。"""
    cleaned = _strip_fences(text)
    return [*_MD_LINK.findall(cleaned), *_HTML_REF.findall(cleaned)]


def _link_errors(root: Path) -> list[str]:
    """本地链接必须指向存在的文件; 带锚点时锚点也要存在。"""
    errors: list[str] = []
    for source in _markdown_files(root):
        text = source.read_text(encoding="utf-8")
        rel = _display(source, root)
        for raw in _iter_targets(text):
            if _EXTERNAL.match(raw.strip()):
                continue
            path_part, anchor = _split_target(raw)
            if not path_part and not anchor:
                continue
            target = source if not path_part else (source.parent / path_part).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError:
                errors.append(f"{rel} 链接越出仓库: {raw}")
                continue
            if path_part and not target.exists():
                errors.append(f"{rel} 引用不存在: {path_part}")
                continue
            if not anchor:
                continue
            check_file = target if target.is_file() else source
            if check_file.suffix.lower() != ".md":
                continue
            if anchor not in _anchors(check_file):
                errors.append(f"{rel} 锚点不存在: {raw}")
    return errors


def _status_number_errors(root: Path) -> list[str]:
    """门禁数字只允许写在根 AGENTS.md; 其他地方出现就报错。"""
    errors: list[str] = []
    for rel in _STATUS_FILES:
        path = root / rel
        if not path.is_file():
            continue
        for match in _GATE_NUMBER.finditer(path.read_text(encoding="utf-8")):
            errors.append(f"{rel} 不应重复门禁数字: {match.group(0)}; 统一写 AGENTS.md")
    return errors


def _git_toplevel(root: Path) -> Path | None:
    """root 恰好是 git 工作树根时返回该根, 否则返回 None。"""
    # 钩子继承的 GIT_DIR 会让 git -C 把普通目录也当成工作树根。
    if not (root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    toplevel = Path(result.stdout.strip()).resolve()
    if toplevel != root.resolve():
        return None
    return toplevel


def _tracked_markdown_files(root: Path) -> list[str] | None:
    """git 仓库内返回已跟踪的 .md 相对路径; 否则返回 None 让调用方改走目录遍历。"""
    if _git_toplevel(root) is None:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "*.md"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    files = [line.strip().replace("\\", "/") for line in result.stdout.splitlines() if line.strip()]
    return sorted(files)


def _walk_markdown_files(root: Path) -> list[str]:
    """遍历仓库根收集 .md, 跳过虚拟环境、依赖和缓存目录。"""
    found: list[str] = []
    for path in root.rglob("*.md"):
        if any(part in _SKIP_DIR_NAMES for part in path.relative_to(root).parts[:-1]):
            continue
        if path.is_file():
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def _markdown_inventory(root: Path) -> list[str]:
    """列出需要接受白名单检查的 .md 文件。"""
    tracked = _tracked_markdown_files(root)
    if tracked is not None:
        return tracked
    return _walk_markdown_files(root)


def _whitelist_errors(root: Path) -> list[str]:
    """白名单之外的 .md 一律拒绝。"""
    errors: list[str] = []
    for rel in _markdown_inventory(root):
        if rel not in ALLOWED_MARKDOWN_FILES:
            errors.append(f"{rel} 不在 markdown 白名单内")
    return errors


def _mermaid_errors(root: Path) -> list[str]:
    """Mermaid 在手机端不渲染, 说明文档里一律拒绝。"""
    errors: list[str] = []
    for rel in _markdown_inventory(root):
        path = root / rel
        if not path.is_file():
            continue
        if _MERMAID_FENCE.search(path.read_text(encoding="utf-8")):
            errors.append(f"{rel} 含 Mermaid 图; 手机端不渲染, 改用表格或文字")
    return errors


def _line_count(path: Path) -> int:
    """按文本行计数, 末尾无换行的最后一行也算一行。"""
    return len(path.read_text(encoding="utf-8").splitlines())


def _entry_doc_line_errors(root: Path) -> list[str]:
    """入口文档超过行数上限就报错。"""
    errors: list[str] = []
    for rel, cap in ENTRY_DOC_LINE_CAPS.items():
        path = root / rel
        if not path.is_file():
            continue
        count = _line_count(path)
        if count > cap:
            errors.append(f"{rel} 有 {count} 行, 超过上限 {cap}")
    return errors


def check_repo(root: Path = REPO_ROOT) -> list[str]:
    """检查一个仓库根, 返回错误清单; 空清单表示全过。"""
    errors: list[str] = []
    if not (root / "docs" / "README.md").is_file():
        errors.append("docs/README.md 不存在")
    errors.extend(_link_errors(root))
    errors.extend(_status_number_errors(root))
    errors.extend(_whitelist_errors(root))
    errors.extend(_mermaid_errors(root))
    errors.extend(_entry_doc_line_errors(root))
    return errors


def main() -> int:
    """命令行入口: 打印错误清单并返回退出码。"""
    errors = check_repo(REPO_ROOT)
    if errors:
        print(f"docs-check 失败 ({len(errors)} 项):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("docs-check: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
