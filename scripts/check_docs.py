"""文档一致性检查。

检查六件事:
1. docs 下每个 AX.md 都出现在 docs/README.md 的索引里。
2. 每个 AX.md 都有目的、不变量、验证、复用、依赖五个小节。
3. A0 声明的 MESSAGE_ROLES、EVENT_TYPES、ENTRY_KINDS 数量与代码一致。
4. docs/README.md 声明的会话 EVENT_TYPES 类数与 agent.entry 一致。
5. docs/README.md 引用的 docs 下 .md 文件都存在。
6. 当前门禁数字只在根 AGENTS.md 出现, 其他说明文档不重复写。

跑法:

    uv run python scripts/check_docs.py

退出码 0 表示全过; 1 表示有错误, 错误清单输出到 stderr。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from agent.entry import ENTRY_KINDS
from agent.entry import EVENT_TYPES as RUNTIME_EVENT_TYPES
from ai.event import EVENT_TYPES
from ai.message import MESSAGE_ROLES

REPO_ROOT = Path(__file__).resolve().parents[1]

# 阶段单篇必须有的小节。标题按前缀匹配, 例如 "依赖与下一步" 算 "依赖"。
REQUIRED_SECTIONS: tuple[str, ...] = ("目的", "不变量", "验证", "复用", "依赖")

# A0 声明的规范集合数量以代码为准。
COLLECTION_COUNTS: dict[str, int] = {
    "MESSAGE_ROLES": len(MESSAGE_ROLES),
    "EVENT_TYPES": len(EVENT_TYPES),
    "ENTRY_KINDS": len(ENTRY_KINDS),
}

# README 里非文档页的 .md 名字: AX.md 是阶段单篇的占位名, SKILL.md 是技能格式,
# AGENTS.md 是全局说明文件, 都不在 docs 下。
_PLACEHOLDER_NAMES = frozenset({"AX.md", "SKILL.md", "AGENTS.md"})

_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_MD_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_./~-])((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md)(?![A-Za-z0-9_./-])"
)
_DECLARED_COUNT = re.compile(r"`(MESSAGE_ROLES|EVENT_TYPES|ENTRY_KINDS)`\s*\((\d+)\)")
# docs/README 的会话事件类数声明: "`EVENT_TYPES` 列 18 类".
_README_RUNTIME_EVENT_COUNT = re.compile(r"`EVENT_TYPES`\s*列\s*(\d+)\s*类")

# 当前门禁数字只放在根 AGENTS.md; 其他说明文档重复写会漂 (曾停在 806 passed).
_STATUS_FILES: tuple[str, ...] = (
    "README.md",
    "docs/README.md",
    "docs/plan.md",
    "docs/providers.md",
)
_GATE_NUMBER = re.compile(r"\d+\s+passed|覆盖率\s*\d+(?:\.\d+)?\s*%")


def _display(path: Path, root: Path) -> str:
    """显示相对 root 的路径, root 外的路径原样返回。"""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _phase_docs(root: Path) -> list[Path]:
    """docs 下的阶段单篇, 按文件名排序。"""
    docs = root / "docs"
    return sorted(path for path in docs.glob("A*.md") if re.fullmatch(r"A\d+\.md", path.name))


def _index_errors(root: Path, phase_docs: list[Path], readme: str) -> list[str]:
    """每个阶段单篇都必须在 README 里出现过。"""
    errors: list[str] = []
    for path in phase_docs:
        pattern = rf"(?<![\w.-]){re.escape(path.name)}(?![\w.-])"
        if re.search(pattern, readme) is None:
            errors.append(f"{_display(path, root)} 未出现在 docs/README.md 的索引里")
    return errors


def _section_errors(root: Path, path: Path, text: str) -> list[str]:
    """每个阶段单篇都要有五个固定小节。"""
    headings = [match.group(1) for match in _HEADING.finditer(text)]
    errors: list[str] = []
    for name in REQUIRED_SECTIONS:
        if not any(heading.startswith(name) for heading in headings):
            errors.append(f"{_display(path, root)} 缺小节: {name}")
    return errors


def _collection_errors(root: Path) -> list[str]:
    """A0 声明的三个规范集合数量必须和代码一致。"""
    a0 = root / "docs" / "A0.md"
    if not a0.is_file():
        return ["docs/A0.md 不存在"]
    text = a0.read_text(encoding="utf-8")
    declared = {name: int(count) for name, count in _DECLARED_COUNT.findall(text)}
    errors: list[str] = []
    for name, expected in COLLECTION_COUNTS.items():
        if name not in declared:
            errors.append(f"docs/A0.md 未声明 `{name}`(N)")
        elif declared[name] != expected:
            errors.append(f"docs/A0.md 声明 {name}={declared[name]}, 代码是 {expected}")
    return errors


def _readme_event_count_errors(root: Path) -> list[str]:
    """docs/README 声明的会话事件类数必须和 agent.entry.EVENT_TYPES 一致。"""
    readme_path = root / "docs" / "README.md"
    if not readme_path.is_file():
        return []
    text = readme_path.read_text(encoding="utf-8")
    match = _README_RUNTIME_EVENT_COUNT.search(text)
    if match is None:
        return ["docs/README.md 未声明 `EVENT_TYPES` 列 N 类"]
    declared = int(match.group(1))
    expected = len(RUNTIME_EVENT_TYPES)
    if declared != expected:
        return [f"docs/README.md 声明会话 EVENT_TYPES={declared}, 代码是 {expected}"]
    return []


def _resolve_reference(root: Path, token: str) -> Path | None:
    """把 README 里的 .md 引用解析成实际文件, 找不到返回 None。"""
    if token.startswith("docs/"):
        candidates = [root / token]
    else:
        # 没有 docs/ 前缀时依次按 docs、docs/internals、仓库根解析。
        candidates = [
            root / "docs" / token,
            root / "docs" / "internals" / token,
            root / token,
        ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _reference_errors(root: Path) -> list[str]:
    """README 引用的每个 .md 都必须存在。"""
    readme_path = root / "docs" / "README.md"
    if not readme_path.is_file():
        return ["docs/README.md 不存在"]
    readme = readme_path.read_text(encoding="utf-8")
    errors: list[str] = []
    for token in sorted(set(_MD_REFERENCE.findall(readme))):
        if Path(token).name in _PLACEHOLDER_NAMES:
            continue
        if _resolve_reference(root, token) is None:
            errors.append(f"docs/README.md 引用不存在: {token}")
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
    readme_path = root / "docs" / "README.md"
    if not readme_path.is_file():
        return ["docs/README.md 不存在"]
    readme = readme_path.read_text(encoding="utf-8")
    phase_docs = _phase_docs(root)
    if not phase_docs:
        return ["docs 下没有阶段单篇 A*.md"]
    errors: list[str] = []
    errors.extend(_index_errors(root, phase_docs, readme))
    for path in phase_docs:
        errors.extend(_section_errors(root, path, path.read_text(encoding="utf-8")))
    errors.extend(_collection_errors(root))
    errors.extend(_readme_event_count_errors(root))
    errors.extend(_reference_errors(root))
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
