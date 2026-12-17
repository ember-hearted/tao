"""文档一致性检查器的测试。

真实仓库必须零错误; 临时目录注入错误时必须报出来。
"""

from __future__ import annotations

from pathlib import Path

from scripts.check_docs import check_repo

REPO_ROOT = Path(__file__).resolve().parents[1]


def _phase_doc(title: str) -> str:
    """造一篇小节齐全的阶段单篇, 规范集合数量故意写成 9。"""
    return f"""# {title}

## 目的

测试。

## 不变量

`MESSAGE_ROLES`(4)、`EVENT_TYPES`(9)、`ENTRY_KINDS`(11)。

## 验证

无。

## 复用

无。

## 依赖与下一步

无。
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_repository_docs_are_consistent() -> None:
    assert check_repo(REPO_ROOT) == []


def test_checker_reports_injected_drift(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    _write(docs / "A0.md", _phase_doc("A0 契约层"))
    _write(docs / "A1.md", "# A1 循环\n\n## 目的\n\n测试。\n")
    _write(docs / "A2.md", _phase_doc("A2 provider"))
    _write(
        docs / "README.md",
        "# docs\n\nA0.md 与 A1.md 的索引见 map。\n\n"
        "`EVENT_TYPES` 列 17 类。\n\n引用 `internals/not-there.md`。\n",
    )

    errors = check_repo(tmp_path)

    assert any("A2.md 未出现在 docs/README.md" in error for error in errors)
    assert any("A1.md 缺小节: 不变量" in error for error in errors)
    assert any("EVENT_TYPES=9" in error for error in errors)
    assert any("会话 EVENT_TYPES=17" in error for error in errors)
    assert any("internals/not-there.md" in error for error in errors)


def test_checker_reports_duplicate_status_number(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    _write(docs / "A0.md", _phase_doc("A0 契约层"))
    _write(
        docs / "README.md",
        "# docs\n\nA0.md 索引见 map。\n\n`EVENT_TYPES` 列 9 类。\n",
    )
    (tmp_path / "README.md").write_text(
        "最近一次收口: 12 passed, 覆盖率 95.50%\n", encoding="utf-8"
    )

    errors = check_repo(tmp_path)

    assert any("README.md 不应重复门禁数字" in error for error in errors)
