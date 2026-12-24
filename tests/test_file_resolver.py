from pathlib import Path

import pytest

from app.files import resolver
from app.files.resolver import find_candidates


def make_file(root: Path, name: str) -> Path:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    return target


def test_recent_first_without_duplicates_or_untrusted_paths(tmp_path: Path) -> None:
    root = tmp_path / "work"
    for folder in ("z", "b", "a", "c", ".git", ".TAO", ".ssh", ".env.local"):
        make_file(root, f"{folder}/notes.txt")
    outside = make_file(tmp_path, "notes.txt")
    recent = (
        str(outside),
        "../notes.txt",
        ".git/notes.txt",
        "missing/notes.txt",
        r"z\notes.txt",
        "z/notes.txt",
        str(root / "c/notes.txt"),
    )
    assert find_candidates(root, "notes.txt", recent).paths == [
        "z/notes.txt",
        "c/notes.txt",
        "a/notes.txt",
        "b/notes.txt",
    ]


def test_only_missing_bare_names(tmp_path: Path) -> None:
    target = make_file(tmp_path, "src/sub/file.py")
    assert find_candidates(tmp_path, "file.py").paths == ["src/sub/file.py"]
    for name in ("", ".", "..", "./file.py", "sub/file.py", r"sub\file.py", str(target), "*.py"):
        assert find_candidates(tmp_path, name).paths == []
    direct = make_file(tmp_path, "file.py")
    assert find_candidates(tmp_path, direct.name).paths == []
    direct.unlink()
    direct.mkdir()
    assert find_candidates(tmp_path, direct.name).paths == []


def test_no_sensitive_names(tmp_path: Path) -> None:
    for name in (".env", ".env.prod", "private.PEM", "private.key", ".npmrc"):
        make_file(tmp_path, f"src/{name}")
        assert find_candidates(tmp_path, name, (f"src/{name}",)).paths == []


def test_links_are_not_candidates_or_search_roots(tmp_path: Path) -> None:
    root = tmp_path / "work"
    target = make_file(root, "src/file.py")
    try:
        (root / "alias").symlink_to(target.parent, target_is_directory=True)
        (root / "src/link.py").symlink_to(target)
        (root / "broken.py").symlink_to(root / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    make_file(root, "src/broken.py")
    assert find_candidates(root, "file.py", ("alias/file.py",)).paths == ["src/file.py"]
    assert find_candidates(root, "link.py", ("src/link.py",)).paths == []
    assert find_candidates(root, "broken.py").paths == []


def test_truncated_search_cannot_confirm_unique(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_file(tmp_path, "src/file.py")
    make_file(tmp_path, "src/deep/file.py")
    monkeypatch.setattr(resolver, "_MAX_ENTRIES", 3)
    result = find_candidates(tmp_path, "file.py", ("src/file.py",))
    assert result.paths == ["src/file.py"]
    assert not result.complete
