"""提交时文档同步检查器的测试。

覆盖四类放行 (无 staged, 有文档改动, 只改 tests, 有效豁免)、
两类拦截 (src 改动无文档, 豁免原因不足) 与映射建议的排序。
"""

from __future__ import annotations

from scripts.check_docs_sync import check, evaluate, notices, skip_reason, suggested_docs

CODE = ["src/app/main.py", "src/runtime/runtime.py"]
SKIP_ENV = "LEARN_DOCS_SKIP"


def test_no_staged_files_passes() -> None:
    assert evaluate([]) == []
    assert notices([]) == []


def test_source_change_without_docs_fails_with_suggestions() -> None:
    errors = evaluate(CODE)
    assert errors
    joined = "\n".join(errors)
    assert "src/ 改动" in joined
    assert "src/app/main.py" in joined
    assert "docs/A8.md" in joined
    assert "docs/A4.md" in joined
    assert "docs/plan.md" in joined
    assert SKIP_ENV in joined


def test_source_change_with_phase_doc_passes() -> None:
    assert evaluate([*CODE, "docs/A8.md"]) == []
    assert evaluate([*CODE, "docs/plan.md"]) == []


def test_source_change_with_readme_or_agents_passes() -> None:
    assert evaluate([*CODE, "README.md"]) == []
    assert evaluate([*CODE, "AGENTS.md"]) == []


def test_tests_only_change_passes_with_number_notice() -> None:
    assert evaluate(["tests/test_docs_sync.py"]) == []
    hints = notices(["tests/test_docs_sync.py"])
    assert len(hints) == 1
    assert "当前状态数字" in hints[0]


def test_empty_skip_reason_is_not_an_exemption() -> None:
    assert check(CODE, {SKIP_ENV: ""}) != []
    assert check(CODE, {SKIP_ENV: "     "}) != []
    assert skip_reason({SKIP_ENV: ""}) is None


def test_short_skip_reason_is_not_an_exemption() -> None:
    assert check(CODE, {SKIP_ENV: "跳过"}) != []
    assert skip_reason({SKIP_ENV: "跳过"}) is None


def test_long_skip_reason_exempts() -> None:
    reason = "只改内部重构, 不需要改文档"
    assert check(CODE, {SKIP_ENV: reason}) == []
    assert skip_reason({SKIP_ENV: reason}) == reason


def test_suggested_docs_follow_the_phase_map() -> None:
    assert suggested_docs(["src/coding/tools/read.py"]) == ["docs/A3.md", "docs/plan.md"]
    assert suggested_docs(CODE) == ["docs/A4.md", "docs/A8.md", "docs/plan.md"]
    assert suggested_docs(["src/newpkg/x.py"]) == ["docs/README.md", "docs/plan.md"]
