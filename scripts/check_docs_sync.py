"""提交时文档同步检查: staged 有代码改动时必须有文档改动。

规则:
1. staged 路径里有 src/ 改动, 而 docs/, README.md, AGENTS.md 都没有改动 ->
   失败, 错误清单带上改动过的代码与建议同步的阶段单篇。
2. 代码路径映射到 A0-A11: ai 契约 -> A0, 循环 -> A1, 供应商 -> A2,
   只读工具 -> A3, 会话 -> A4, 写工具与插件 -> A5, 提示 -> A6,
   压缩 -> A7, 应用层 -> A8, 扩展、技能与 MCP 适配 -> A9,
    多代理与任务板 -> A10, 通用 agent 装配与 IM/定时任务 -> A11;
    总是附带 docs/plan.md。映射不到的路径建议 docs/README.md。
   能力归属: MCP 与扩展同属对外接入面, 归 A9; 上下文插件跟写工具一档, 归 A5;
   多代理工具跟 Agent 编排一档, 归 A10。
3. 只改 tests/ 不拦, 打印一条提示: 测试数变化时同步当前的数字。
4. 显式豁免: 环境变量 TAO_DOCS_SKIP 写原因, 至少 5 个字符;
   空值与太短的原因都不算豁免。

跑法:

    uv run python scripts/check_docs_sync.py

退出码 0 表示通过或已豁免; 1 表示需要同步文档。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SKIP_ENV = "TAO_DOCS_SKIP"
SKIP_MIN_LENGTH = 5

CODE_PREFIX = "src/"
TESTS_PREFIX = "tests/"
README_DOC = "docs/README.md"
PLAN_DOC = "docs/plan.md"

# 算作"改了文档"的路径: docs/ 下任意文件, 以及根目录这两个说明文件。
DOC_PREFIXES: tuple[str, ...] = ("docs/",)
DOC_FILES: frozenset[str] = frozenset({"README.md", "AGENTS.md"})

# 代码路径前缀 -> 阶段单篇。最长前缀优先, 所以目录用结尾带 / 的写法。
PHASE_DOC_MAP: tuple[tuple[str, str], ...] = (
    ("src/ai/providers/", "docs/A2.md"),
    ("src/ai/", "docs/A0.md"),
    ("src/agent/loop.py", "docs/A1.md"),
    ("src/agent/agent.py", "docs/A1.md"),
    ("src/agent/permissions.py", "docs/A1.md"),
    ("src/agent/extensions/", "docs/A9.md"),
    ("src/agent/skills/", "docs/A9.md"),
    ("src/agent/mcp/", "docs/A9.md"),
    ("src/agent/plugins/", "docs/A5.md"),
    ("src/agent/multiagent/", "docs/A10.md"),
    ("src/agent/agents.py", "docs/A10.md"),
    ("src/agent/team.py", "docs/A10.md"),
    ("src/agent/im/", "docs/A11.md"),
    ("src/agent/schedule/", "docs/A11.md"),
    ("src/agent/profile.py", "docs/A11.md"),
    ("src/agent/general.py", "docs/A11.md"),
    ("src/agent/prompt.py", "docs/A6.md"),
    ("src/agent/compaction.py", "docs/A7.md"),
    ("src/agent/", "docs/A4.md"),
    ("src/workspace/tools/read.py", "docs/A3.md"),
    ("src/workspace/tools/write.py", "docs/A5.md"),
    ("src/workspace/tools/edit.py", "docs/A5.md"),
    ("src/workspace/tools/bash.py", "docs/A5.md"),
    ("src/workspace/tools/file_lock.py", "docs/A5.md"),
    ("src/workspace/tools/", "docs/A3.md"),
    ("src/workspace/", "docs/A3.md"),
    ("src/app/host.py", "docs/A11.md"),
    ("src/app/agents.py", "docs/A11.md"),
    ("src/app/profiles/", "docs/A11.md"),
    ("src/app/", "docs/A8.md"),
)
_PHASE_DOCS_BY_LENGTH = tuple(sorted(PHASE_DOC_MAP, key=lambda item: len(item[0]), reverse=True))

# 错误清单里最多列出的代码文件数, 避免一次大改动刷屏。
_MAX_LISTED = 8


def _normalize(paths: list[str]) -> list[str]:
    """去掉首尾空白, 统一成 / 分隔, 丢掉空串。"""
    return [path.strip().replace("\\", "/") for path in paths if path.strip()]


def _is_doc(path: str) -> bool:
    """docs/ 下任意文件, 或根目录 README.md / AGENTS.md, 算文档改动。"""
    return path.startswith(DOC_PREFIXES) or path in DOC_FILES


def _phase_doc(path: str) -> str | None:
    """按最长前缀把代码路径映射到阶段单篇, 映射不到返回 None。"""
    for prefix, doc in _PHASE_DOCS_BY_LENGTH:
        if path.startswith(prefix):
            return doc
    return None


def _phase_number(doc: str) -> int:
    """docs/A8.md -> 8, 用于按 A0-A10 的顺序排建议。"""
    return int(doc.removeprefix("docs/A").removesuffix(".md"))


def _summarize(paths: list[str]) -> str:
    """列出改动路径, 超过上限时只列前几个并报总数。"""
    if len(paths) <= _MAX_LISTED:
        return ", ".join(paths)
    return f"{', '.join(paths[:_MAX_LISTED])} 等 {len(paths)} 个"


def suggested_docs(code_paths: list[str]) -> list[str]:
    """按代码路径给出建议同步的文档: 阶段单篇按编号排序, 再补总清单。"""
    paths = _normalize(code_paths)
    phases = sorted(
        {doc for path in paths if (doc := _phase_doc(path)) is not None},
        key=_phase_number,
    )
    suggestions = list(phases)
    if any(_phase_doc(path) is None for path in paths):
        suggestions.append(README_DOC)
    suggestions.append(PLAN_DOC)
    return suggestions


def evaluate(staged_paths: list[str]) -> list[str]:
    """纯函数: 按 staged 路径判断是否缺文档改动, 返回错误清单。"""
    paths = _normalize(staged_paths)
    code = [path for path in paths if path.startswith(CODE_PREFIX)]
    if not code:
        return []
    if any(_is_doc(path) for path in paths):
        return []
    return [
        "staged 有 src/ 改动, 但 docs/, README.md, AGENTS.md 都没有改动",
        f"改动代码: {_summarize(code)}",
        f"建议同步文档: {', '.join(suggested_docs(code))}",
        f'确不需要改文档时: {SKIP_ENV}="原因至少 {SKIP_MIN_LENGTH} 个字符" git commit ...',
    ]


def notices(staged_paths: list[str]) -> list[str]:
    """纯函数: 打印用的提示, 不算错误。"""
    paths = _normalize(staged_paths)
    if not any(path.startswith(TESTS_PREFIX) for path in paths):
        return []
    return ["staged 改了 tests/: 测试数或覆盖率变化时, 同步 AGENTS.md 里的当前状态数字"]


def skip_reason(environ: Mapping[str, str]) -> str | None:
    """纯函数: 读豁免变量; 原因不足 5 个字符时返回 None, 视为未豁免。"""
    reason = environ.get(SKIP_ENV, "").strip()
    if len(reason) < SKIP_MIN_LENGTH:
        return None
    return reason


def check(staged_paths: list[str], environ: Mapping[str, str]) -> list[str]:
    """纯函数: 带豁免判断的完整检查; 空清单表示通过。"""
    if skip_reason(environ) is not None:
        return []
    return evaluate(staged_paths)


def read_staged_paths(root: Path = REPO_ROOT) -> list[str]:
    """git diff --cached 取 staged 路径; git 不可用或无 staged 时返回空清单。"""
    try:
        result = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            cwd=root,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def main() -> int:
    """命令行入口: 打印提示、错误清单并返回退出码。"""
    paths = read_staged_paths()
    for notice in notices(paths):
        print(f"docs-sync 提示: {notice}", file=sys.stderr)
    raw = os.environ.get(SKIP_ENV, "")
    reason = skip_reason(os.environ)
    if reason is not None:
        print(f"docs-sync WARNING: 已按 {SKIP_ENV} 豁免文档同步检查: {reason}", file=sys.stderr)
    elif raw:
        print(
            f"docs-sync: {SKIP_ENV} 的原因不足 {SKIP_MIN_LENGTH} 个字符, 不视为豁免",
            file=sys.stderr,
        )
    errors = check(paths, os.environ)
    if errors:
        print(f"docs-sync 失败 ({len(errors)} 项):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("docs-sync: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
