"""文档一致性检查。

检查两件事:
1. README.md、AGENTS.md 与 docs/**/*.md 里的本地链接指向存在的文件, 锚点也存在。
2. 说明文档不写死测试通过数和覆盖率。

跑法:

    uv run python scripts/check_docs.py

退出码 0 表示全过; 1 表示有错误, 错误清单输出到 stderr。
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

# 当前门禁数字只放在根 AGENTS.md; 其他地方出现就报错。
_STATUS_FILES: tuple[str, ...] = (
    "README.md",
    "docs/README.md",
    "docs/providers.md",
)
_GATE_NUMBER = re.compile(r"\d+\s+passed|覆盖率\s*\d+(?:\.\d+)?\s*%")

_FENCE = re.compile(r"```.*?```", re.DOTALL)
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
    files = [root / "README.md", root / "AGENTS.md"]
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


def check_repo(root: Path = REPO_ROOT) -> list[str]:
    """检查一个仓库根, 返回错误清单; 空清单表示全过。"""
    errors: list[str] = []
    if not (root / "docs" / "README.md").is_file():
        errors.append("docs/README.md 不存在")
    errors.extend(_link_errors(root))
    errors.extend(_status_number_errors(root))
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
