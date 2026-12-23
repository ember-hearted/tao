"""文档一致性检查器的测试。

真实仓库必须零错误; 临时目录注入错误时必须报出来。
"""

from __future__ import annotations

from pathlib import Path

from scripts.check_docs import check_repo

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_repository_docs_are_consistent() -> None:
    assert check_repo(REPO_ROOT) == []


def test_checker_reports_injected_drift(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    _write(docs / "README.md", "# docs\n\n见 [缺失](missing.md) 与 [坏锚点](ok.md#没有这一节)。\n")
    _write(docs / "ok.md", "# 存在的标题\n")
    _write(tmp_path / "README.md", "# tao\n\n[文档](docs/README.md)\n")
    _write(tmp_path / "AGENTS.md", "# AGENTS\n")

    errors = check_repo(tmp_path)

    assert any("missing.md" in error for error in errors)
    assert any("ok.md#没有这一节" in error for error in errors)


def test_checker_reports_duplicate_status_number(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    _write(docs / "README.md", "# docs\n")
    (tmp_path / "README.md").write_text(
        "最近一次收口: 12 passed, 覆盖率 95.50%\n", encoding="utf-8"
    )

    errors = check_repo(tmp_path)

    assert any("README.md 不应重复门禁数字" in error for error in errors)
