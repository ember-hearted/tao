"""发布版本策略与 release.py 预演命令."""

from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from scripts.release import (
    ReleaseError,
    format_dry_run,
    main,
    parse_version,
    read_project_version,
    release_commands,
    resolve_release,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pyproject(path: Path, version: str) -> Path:
    path.write_text(f'[project]\nname = "tao"\nversion = "{version}"\n', encoding="utf-8")
    return path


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
