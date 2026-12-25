"""发布版本策略与 release.py 预演命令."""

from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from scripts.release import (
    NOTES_TEMPLATE,
    NotesSummary,
    ReleaseError,
    format_dry_run,
    main,
    parse_version,
    read_notes_file,
    read_project_version,
    release_commands,
    render_notes_template,
    resolve_release,
    validate_notes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pyproject(path: Path, version: str) -> Path:
    path.write_text(f'[project]\nname = "tao"\nversion = "{version}"\n', encoding="utf-8")
    return path


def _simple_notes(
    zh: str = "### 新增\n\n- 改动 #1",
    en: str = "### Added\n\n- Change #1",
) -> str:
    return f"## 中文\n\n{zh}\n\n## English\n\n{en}\n"


def _valid_notes() -> str:
    return (
        "## 中文\n\n"
        "### 新增\n\n"
        "- 支持发布说明校验 #140\n"
        "- 增加命令行入口 #141\n\n"
        "### 修复\n\n"
        "- 修正版本比较 #142\n\n"
        "---\n\n"
        "## English\n\n"
        "### Added\n\n"
        "- Validate release notes #140\n"
        "- Add CLI entry points #141\n\n"
        "### Fixed\n\n"
        "- Fix version comparison #142\n"
    )


@pytest.mark.parametrize(
    ("version", "prerelease"),
    [
        ("0.1.0", False),
        ("1.2.3", False),
        ("0.1.0rc1", True),
        ("0.1.0rc0", True),
        ("2.0.0rc12", True),
        ("0.1.0a1", True),
        ("1.0.0a0", True),
    ],
)
def test_parse_version_accepts_policy_versions(version: str, prerelease: bool) -> None:
    release = parse_version(version)
    assert release.version == version
    assert release.tag == f"v{version}"
    assert release.prerelease is prerelease


@pytest.mark.parametrize(
    "version",
    [
        "",
        "0.1",
        "0.1.0.0",
        "v0.1.0",
        "0.1.0.dev1",
        "0.1.0b1",
        "0.1.0beta1",
        "0.1.0nightly",
        "0.1.0canary",
        "0.1.0-rc.1",
        "0.1.0-alpha.1",
        "0.1.0-rc1",
        "0.1.0rc",
        "0.1.0a",
        "01.0.0",
        "0.1.0rc01",
        "0.1.0.post1",
    ],
)
def test_parse_version_rejects_disallowed_versions(version: str) -> None:
    with pytest.raises(ReleaseError, match="不符合发布策略"):
        parse_version(version)


def test_release_commands_mark_prerelease() -> None:
    stable = parse_version("0.1.0")
    candidate = parse_version("0.1.0rc1")
    alpha = parse_version("0.1.0a1")
    assert release_commands(stable) == ("git tag v0.1.0", "gh release create v0.1.0")
    assert release_commands(candidate) == (
        "git tag v0.1.0rc1",
        "gh release create v0.1.0rc1 --prerelease",
    )
    assert release_commands(alpha) == (
        "git tag v0.1.0a1",
        "gh release create v0.1.0a1 --prerelease",
    )
    assert "--prerelease" not in format_dry_run(stable)
    assert "gh release create v0.1.0rc1 --prerelease" in format_dry_run(candidate)


def test_resolve_release_requires_pyproject_match(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    release = resolve_release(None, pyproject)
    assert release.tag == "v0.1.0rc1"
    assert resolve_release("0.1.0rc1", pyproject).prerelease is True
    with pytest.raises(ReleaseError, match="不一致"):
        resolve_release("0.1.0", pyproject)


def test_read_project_version_rejects_missing_fields(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    with pytest.raises(ReleaseError, match="读不了"):
        read_project_version(missing)
    empty = tmp_path / "empty.toml"
    empty.write_text("[tool]\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match=r"缺少 \[project\]"):
        read_project_version(empty)
    no_version = tmp_path / "no-version.toml"
    no_version.write_text('[project]\nname = "tao"\n', encoding="utf-8")
    with pytest.raises(ReleaseError, match=r"project\.version"):
        read_project_version(no_version)


def test_repository_version_matches_reset_line() -> None:
    version = read_project_version(REPO_ROOT / "pyproject.toml")
    assert version == "0.1.0rc1"
    release = resolve_release(None, REPO_ROOT / "pyproject.toml")
    assert release.tag == "v0.1.0rc1"
    assert release.prerelease is True


def test_cli_check_and_dry_run(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["--check", "--pyproject", str(pyproject)]) == 0
    text = out.getvalue()
    assert "version: 0.1.0rc1" in text
    assert "tag: v0.1.0rc1" in text
    assert "prerelease: true" in text
    assert "git tag" not in text

    dry = io.StringIO()
    with redirect_stdout(dry):
        assert main(["--dry-run", "--pyproject", str(pyproject)]) == 0
    dry_text = dry.getvalue()
    assert "git tag v0.1.0rc1" in dry_text
    assert "gh release create v0.1.0rc1 --prerelease" in dry_text

    err = io.StringIO()
    with redirect_stderr(err):
        assert main(["0.1.0-rc.1", "--check", "--pyproject", str(pyproject)]) == 1
    assert "不符合发布策略" in err.getvalue()


def test_cli_stable_dry_run_omits_prerelease(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0")
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["--dry-run", "0.1.0", "--pyproject", str(pyproject)]) == 0
    text = out.getvalue()
    assert "git tag v0.1.0" in text
    assert "gh release create v0.1.0" in text
    assert "--prerelease" not in text
    assert "prerelease: false" in text


def test_notes_template_shows_structure_and_fails_validation() -> None:
    text = render_notes_template()
    assert text == NOTES_TEMPLATE
    assert text.index("## 中文") < text.index("## English")
    assert "### " in text
    assert "- " in text
    assert "TODO" in text
    assert "#<" in text
    with pytest.raises(ReleaseError) as excinfo:
        validate_notes(text)
    message = str(excinfo.value)
    assert "TODO" in message
    assert "#<" in message


def test_validate_notes_returns_counts_for_valid_notes() -> None:
    summary = validate_notes(_valid_notes())
    assert summary == NotesSummary(languages=2, subsections=4, bullets=6)


def test_validate_notes_allows_preface_outside_language_sections() -> None:
    text = (
        "> **Pre-release / 预发布说明**：实验性模块见下。\n\n"  # noqa: RUF001
        "---\n\n" + _valid_notes() + "\n---\n"
    )
    summary = validate_notes(text)
    assert summary == NotesSummary(languages=2, subsections=4, bullets=6)


def test_validate_notes_accepts_multiple_references_and_inline_code() -> None:
    text = _simple_notes(
        zh="### 新增\n\n- 改动（#119、#137、#139）",  # noqa: RUF001
        en="### Added\n\n- Change with `#119` and `#137`",
    )
    summary = validate_notes(text)
    assert summary == NotesSummary(languages=2, subsections=2, bullets=2)


def test_validate_notes_rejects_missing_language_headings() -> None:
    with pytest.raises(ReleaseError, match=r"缺少.*中文"):
        validate_notes("## English\n\n### Added\n\n- Change #1\n")
    with pytest.raises(ReleaseError, match=r"缺少.*English"):
        validate_notes("## 中文\n\n### 新增\n\n- 改动 #1\n")


def test_validate_notes_rejects_duplicate_language_headings() -> None:
    text = _simple_notes() + "\n## 中文\n\n### 新增\n\n- 改动 #2\n"
    with pytest.raises(ReleaseError, match="重复"):
        validate_notes(text)


def test_validate_notes_rejects_wrong_language_order() -> None:
    text = "## English\n\n### Added\n\n- Change #1\n\n## 中文\n\n### 新增\n\n- 改动 #1\n"
    with pytest.raises(ReleaseError, match="之前"):
        validate_notes(text)


def test_validate_notes_rejects_unknown_language_heading() -> None:
    text = _simple_notes().replace("## English\n", "## 日本語\n\n## English\n")
    with pytest.raises(ReleaseError, match="未知的二级标题"):
        validate_notes(text)


def test_validate_notes_requires_subsection_in_each_language() -> None:
    text = "## 中文\n\n## English\n\n### Added\n\n- Change #1\n"
    with pytest.raises(ReleaseError, match="至少需要一个"):
        validate_notes(text)


def test_validate_notes_rejects_empty_subsection_title() -> None:
    text = _simple_notes(zh="### \n\n- 改动 #1")
    with pytest.raises(ReleaseError, match="小节标题为空"):
        validate_notes(text)


def test_validate_notes_requires_bullet_in_each_subsection() -> None:
    text = _simple_notes(zh="### 新增\n")
    with pytest.raises(ReleaseError, match=r"至少需要一个.*列表项"):
        validate_notes(text)


@pytest.mark.parametrize("item", ["* 改动 #1", "+ 改动 #1", "1. 改动 #1"])
def test_validate_notes_rejects_non_dash_bullets(item: str) -> None:
    text = _simple_notes(zh=f"### 新增\n\n{item}")
    with pytest.raises(ReleaseError, match=r"只允许|有序列表"):
        validate_notes(text)


def test_validate_notes_rejects_bullet_before_subsection() -> None:
    text = _simple_notes(zh="- 改动 #1\n\n### 新增\n\n- 改动 #2")
    with pytest.raises(ReleaseError, match="必须位于"):
        validate_notes(text)


def test_validate_notes_rejects_bullet_without_pr_reference() -> None:
    text = _simple_notes(zh="### 新增\n\n- 改动没有引用")
    with pytest.raises(ReleaseError, match="PR 引用"):
        validate_notes(text)


def test_validate_notes_rejects_bare_paragraph() -> None:
    text = _simple_notes(zh="### 新增\n\n- 改动 #1\n\n这是一段说明")
    with pytest.raises(ReleaseError, match="语言区只允许"):
        validate_notes(text)


@pytest.mark.parametrize(
    "marker",
    [
        "TODO",
        "TBD",
        "FIXME",
        "#<",
        "#PR",
        "<!--",
        "{{",
        "}}",
        "待填写",
        "待补充",
        "请填写",
        "在此填写",
    ],
)
def test_validate_notes_rejects_placeholders(marker: str) -> None:
    text = _simple_notes(zh=f"### 新增\n\n- 改动 {marker} #1")
    with pytest.raises(ReleaseError) as excinfo:
        validate_notes(text)
    assert marker in str(excinfo.value)


def test_validate_notes_reports_all_errors_together() -> None:
    text = "## 中文\n\n### 新增\n\n- 改动没有引用\n\nTODO\n"
    with pytest.raises(ReleaseError) as excinfo:
        validate_notes(text)
    message = str(excinfo.value)
    assert "缺少" in message
    assert "PR 引用" in message
    assert "TODO" in message


def test_read_notes_file_returns_text_and_wraps_oserror(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="读不了"):
        read_notes_file(tmp_path / "missing.md")
    notes = tmp_path / "notes.md"
    notes.write_text(_valid_notes(), encoding="utf-8")
    assert read_notes_file(notes) == _valid_notes()


def test_cli_init_notes_prints_template_without_version(tmp_path: Path) -> None:
    missing_pyproject = tmp_path / "missing.toml"
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["--init-notes", "--pyproject", str(missing_pyproject)]) == 0
    assert out.getvalue() == NOTES_TEMPLATE
    dash = io.StringIO()
    with redirect_stdout(dash):
        assert main(["--init-notes", "-"]) == 0
    assert dash.getvalue() == NOTES_TEMPLATE


def test_cli_init_notes_writes_file_and_creates_parents(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "notes.md"
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert main(["--init-notes", str(path)]) == 0
    assert path.read_text(encoding="utf-8") == NOTES_TEMPLATE
    assert out.getvalue().strip() == str(path)
    assert err.getvalue() == ""


def test_cli_init_notes_refuses_to_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "notes.md"
    path.write_text("keep\n", encoding="utf-8")
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert main(["--init-notes", str(path)]) == 1
    assert out.getvalue() == ""
    assert "拒绝覆盖" in err.getvalue()
    assert path.read_text(encoding="utf-8") == "keep\n"


def test_cli_notes_file_validates_and_prints_summary(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    notes = tmp_path / "notes.md"
    notes.write_text(_valid_notes(), encoding="utf-8")
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["--check", "--notes-file", str(notes), "--pyproject", str(pyproject)]) == 0
    text = out.getvalue()
    assert "version: 0.1.0rc1" in text
    assert "notes: OK" in text
    assert "languages: 2" in text
    assert "subsections: 4" in text
    assert "bullets: 6" in text
    alone = io.StringIO()
    with redirect_stdout(alone):
        assert main(["--notes-file", str(notes), "--pyproject", str(pyproject)]) == 0
    assert "notes: OK" in alone.getvalue()


def test_cli_notes_file_rejects_invalid_notes(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    notes = tmp_path / "notes.md"
    notes.write_text(_simple_notes(zh="### 新增\n\n- 改动没有引用"), encoding="utf-8")
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert main(["--notes-file", str(notes), "--pyproject", str(pyproject)]) == 1
    assert out.getvalue() == ""
    assert "PR 引用" in err.getvalue()


def test_cli_notes_file_reports_unreadable_file(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    err = io.StringIO()
    with redirect_stderr(err):
        assert (
            main(
                [
                    "--notes-file",
                    str(tmp_path / "missing.md"),
                    "--pyproject",
                    str(pyproject),
                ]
            )
            == 1
        )
    assert "读不了" in err.getvalue()


def test_cli_dry_run_with_notes_validates_and_passes_file(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    notes = tmp_path / "notes.md"
    notes.write_text(_valid_notes(), encoding="utf-8")
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["--dry-run", "--notes-file", str(notes), "--pyproject", str(pyproject)]) == 0
    text = out.getvalue()
    assert "notes: OK" in text
    assert "git tag v0.1.0rc1" in text
    assert f"gh release create v0.1.0rc1 --prerelease --notes-file {notes}" in text


def test_cli_dry_run_with_invalid_notes_prints_no_commands(tmp_path: Path) -> None:
    pyproject = _write_pyproject(tmp_path / "pyproject.toml", "0.1.0rc1")
    notes = tmp_path / "notes.md"
    notes.write_text(_simple_notes(zh="### 新增\n\n- 改动没有引用"), encoding="utf-8")
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert main(["--dry-run", "--notes-file", str(notes), "--pyproject", str(pyproject)]) == 1
    assert out.getvalue() == ""
    assert "PR 引用" in err.getvalue()


def test_release_commands_accept_notes_file() -> None:
    release = parse_version("0.1.0")
    assert release_commands(release, notes_file=Path("notes.md")) == (
        "git tag v0.1.0",
        "gh release create v0.1.0 --notes-file notes.md",
    )


def test_format_dry_run_includes_notes_summary_and_file() -> None:
    release = parse_version("0.1.0")
    summary = NotesSummary(languages=2, subsections=1, bullets=1)
    text = format_dry_run(release, notes_file=Path("notes.md"), notes_summary=summary)
    assert "notes: OK languages: 2 subsections: 1 bullets: 1" in text
    assert "gh release create v0.1.0 --notes-file notes.md" in text
