from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import cast

import pytest

from agent.session import SessionStore
from ai.message import JsonValue, TextContent, UserMessage
from app.changeset import (
    CHANGESET_KIND,
    REVIEW_KIND,
    ChangesetError,
    ChangeVersion,
    Requirement,
    change_version,
    current_records,
    latest_changeset,
    latest_review,
    parse_changeset,
    parse_review,
    record_changeset,
    record_review,
    requirement_from,
)

needs_git = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")


def git(path: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", *args], cwd=path, check=True, env=env, capture_output=True, text=True
    )
    return done.stdout.strip()


def commit(repo: Path, message: str) -> None:
    git(repo, "add", ".")
    git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", message)


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-b", "main")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    commit(root, "base")
    git(root, "switch", "-c", "feat")
    (root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    commit(root, "change")
    return root


def version_dict(digest: str = "d" * 64) -> dict[str, JsonValue]:
    return ChangeVersion(
        repo="/repo",
        branch="feat",
        base="HEAD",
        base_commit="abc",
        head="abc",
        digest=digest,
    ).to_dict()


def changeset_data(
    source: str = "e1",
    version: JsonValue = None,
    **overrides: JsonValue,
) -> dict[str, JsonValue]:
    data: dict[str, JsonValue] = {
        "version": version_dict() if version is None else version,
        "requirement_source": source,
        "title": "分页",
        "outcomes": [
            {
                "name": "第二页可翻",
                "expected": "看到第二页",
                "actual": "pytest 通过",
                "status": "pass",
                "evidence": ["ev-1"],
            }
        ],
        "implementation": {"summary": "改列表", "steps": ["读参数", "渲染"]},
        "comparisons": [
            {"title": "翻页", "before": ["无分页"], "after": ["有分页"], "note": "少一次全量加载"}
        ],
        "costs": [{"label": "请求数", "baseline": "1", "current": "2", "note": "按需加载"}],
        "reuse": [{"name": "分页组件", "reused": True, "note": "复用现有组件"}],
        "impact": [
            {"name": "列表页", "paths": ["src/list.py"], "scope": "related", "note": "主改动"},
            {"name": "样式", "paths": ["src/list.css"], "scope": "extra", "note": "顺手改"},
        ],
        "evidence": [
            {
                "id": "ev-1",
                "kind": "command",
                "label": "pytest",
                "outcome": "passed",
                "detail": "4 passed",
            }
        ],
    }
    data.update(overrides)
    return data


def review_data(
    source: str = "e1",
    version: JsonValue = None,
    **overrides: JsonValue,
) -> dict[str, JsonValue]:
    data: dict[str, JsonValue] = {
        "version": version_dict() if version is None else version,
        "requirement_source": source,
        "verdict": "accept",
        "reason": "结果与需求一致",
        "findings": [
            {"severity": "low", "title": "样式偏移", "detail": "一行偏差", "evidence": ["ev-1"]}
        ],
    }
    data.update(overrides)
    return data


def new_store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path))


@needs_git
def test_same_workspace_twice_gives_same_key(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    first = change_version(repo, "worktree")
    second = change_version(repo, "worktree")
    assert first.key == second.key
    assert first.to_dict() == second.to_dict()
    assert first.repo == str(repo.resolve())
    assert first.branch == "feat"
    assert first.base == "HEAD"
    assert first.base_commit == first.head
    assert first.head == git(repo, "rev-parse", "--verify", "HEAD")
    assert first.digest == hashlib.sha256(b"").hexdigest()
    data = first.to_dict()
    assert set(data) == {"repo", "branch", "base", "base_commit", "head", "digest", "key"}
    assert len(first.key) == 16
    assert data["key"] == first.key


@needs_git
def test_changing_one_byte_of_tracked_file_changes_key(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    before = change_version(repo, "worktree")
    (repo / "a.txt").write_text("one\ntwO\n", encoding="utf-8")
    after = change_version(repo, "worktree")
    assert after.key != before.key
    assert after.digest != before.digest


@needs_git
def test_adding_an_untracked_file_changes_worktree_key(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    before = change_version(repo, "worktree")
    (repo / "new.txt").write_text("hello\n", encoding="utf-8")
    with_file = change_version(repo, "worktree")
    assert with_file.key != before.key
    (repo / "new.txt").write_text("hello again\n", encoding="utf-8")
    renamed = change_version(repo, "worktree")
    assert renamed.key != with_file.key


@needs_git
def test_untracked_bytes_are_hashed_raw(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "raw.bin").write_bytes(b"\xff")
    first = change_version(repo, "worktree")
    (repo / "raw.bin").write_bytes(b"\xfe")
    second = change_version(repo, "worktree")
    assert first.digest != second.digest


@needs_git
def test_branch_and_worktree_keys_differ(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    on_branch = change_version(repo, "branch")
    in_worktree = change_version(repo, "worktree")
    assert on_branch.base == "main"
    assert on_branch.base_commit == git(repo, "rev-parse", "main")
    assert on_branch.head == git(repo, "rev-parse", "--verify", "HEAD")
    assert in_worktree.base == "HEAD"
    assert on_branch.key != in_worktree.key
    assert on_branch.digest != in_worktree.digest


@needs_git
def test_uncommitted_change_keeps_branch_key_and_moves_worktree_key(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    branch_before = change_version(repo, "branch")
    worktree_before = change_version(repo, "worktree")
    (repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    assert change_version(repo, "branch").key == branch_before.key
    assert change_version(repo, "worktree").key != worktree_before.key


@needs_git
def test_change_version_rejects_unknown_base_and_non_repo(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(ValueError):
        change_version(repo, "pr")
    with pytest.raises(OSError):
        change_version(tmp_path, "worktree")


def test_requirement_picks_first_real_user_message(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    store.append_message(
        UserMessage(
            content='<system-reminder kind="project-context">项目说明</system-reminder>',
            timestamp=0,
        )
    )
    store.append_message(UserMessage(content="切换了模型", settings_notice=True, timestamp=1))
    store.append_message(
        UserMessage(
            content="source=subagent name=lead/a status=completed\n\n子代理回报", timestamp=2
        )
    )
    store.append_message(UserMessage(content="[后台任务 1] 完成", timestamp=3))
    wanted = store.append_message(UserMessage(content="给列表加分页", timestamp=4))
    store.append_message(UserMessage(content="顺手改一下样式", timestamp=5))
    entries = store.entries()
    found = requirement_from(entries)
    assert found is not None
    assert found.text == "给列表加分页"
    assert found.source == wanted.id
    assert found.at == wanted.at
    assert requirement_from([]) is None


def test_requirement_uses_source_text_and_joined_blocks(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    first = store.append_message(
        UserMessage(
            content=[TextContent(text="第一段"), TextContent(text="第二段")],
            timestamp=0,
        )
    )
    found = requirement_from(store.entries())
    assert found is not None
    assert found.text == "第一段 第二段"
    assert found.source == first.id

    other = new_store(tmp_path / "b")
    other.append_message(
        UserMessage(
            content=[TextContent(text="附加上下文")],
            source_text="真实原文",
            timestamp=0,
        )
    )
    with_source = requirement_from(other.entries())
    assert with_source is not None
    assert with_source.text == "真实原文"


def test_requirement_skips_empty_text(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    store.append_message(UserMessage(content="   ", timestamp=0))
    wanted = store.append_message(UserMessage(content="真需求", timestamp=1))
    found = requirement_from(store.entries())
    assert found is not None
    assert found.source == wanted.id


def test_parse_changeset_round_trip_is_exact() -> None:
    data = changeset_data()
    parsed = parse_changeset(data)
    assert parsed == data
    assert parse_changeset(parsed) == parsed
    outcomes = cast("list[dict[str, JsonValue]]", parsed["outcomes"])
    assert [row["status"] for row in outcomes] == ["pass"]


def test_parse_review_round_trip_is_exact() -> None:
    data = review_data()
    parsed = parse_review(data)
    assert parsed == data
    assert parse_review(parsed) == parsed


def test_pass_without_actual_or_evidence_becomes_unknown() -> None:
    data = changeset_data()
    data["evidence"] = [
        {
            "id": "ev-1",
            "kind": "command",
            "label": "pytest",
            "outcome": "passed",
            "detail": "4 passed",
        },
        {
            "id": "ev-2",
            "kind": "manual",
            "label": "手测",
            "outcome": "unknown",
            "detail": "",
        },
    ]
    data["outcomes"] = [
        {
            "name": "有证据",
            "expected": "e",
            "actual": "跑了",
            "status": "pass",
            "evidence": ["ev-1"],
        },
        {
            "name": "没实际文本",
            "expected": "e",
            "actual": "",
            "status": "pass",
            "evidence": ["ev-1"],
        },
        {"name": "没证据", "expected": "e", "actual": "跑了", "status": "pass", "evidence": []},
        {
            "name": "证据不存在",
            "expected": "e",
            "actual": "跑了",
            "status": "pass",
            "evidence": ["ghost"],
        },
        {
            "name": "混合引用",
            "expected": "e",
            "actual": "跑了",
            "status": "fail",
            "evidence": ["ghost", "ev-1", "ev-1"],
        },
    ]
    parsed = parse_changeset(data)
    outcomes = cast("list[dict[str, JsonValue]]", parsed["outcomes"])
    assert [row["status"] for row in outcomes] == ["pass", "unknown", "unknown", "unknown", "fail"]
    assert outcomes[4]["evidence"] == ["ev-1"]


def test_parse_rejects_invalid_records() -> None:
    with pytest.raises(ChangesetError):
        parse_changeset({})
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(title="x" * 501))
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(title="  "))
    with pytest.raises(ChangesetError):
        parse_changeset(
            changeset_data(version={k: v for k, v in version_dict().items() if k != "key"})
        )
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(version="not-an-object"))
    with pytest.raises(ChangesetError):
        parse_changeset(
            changeset_data(
                outcomes=[{"name": "x", "status": "maybe", "evidence": []}],
                evidence=[],
            )
        )
    with pytest.raises(ChangesetError):
        parse_changeset(
            changeset_data(
                evidence=[
                    {"id": "a", "kind": "k", "label": "l", "outcome": "passed", "detail": ""},
                    {"id": "a", "kind": "k", "label": "l", "outcome": "passed", "detail": ""},
                ]
            )
        )
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(reuse=[{"name": "组件", "reused": "yes", "note": ""}]))
    with pytest.raises(ChangesetError):
        parse_review(review_data(verdict="approve"))
    with pytest.raises(ChangesetError):
        parse_review(review_data(findings=[{"severity": "critical", "title": "x"}]))
    with pytest.raises(ChangesetError):
        parse_review({k: v for k, v in review_data().items() if k != "verdict"})


def test_parse_rejects_version_key_that_does_not_match_fields() -> None:
    wrong_key = version_dict()
    wrong_key["key"] = "0" * 16
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(version=wrong_key))
    with pytest.raises(ChangesetError):
        parse_review(review_data(version=wrong_key))

    moved = version_dict()
    moved["digest"] = "e" * 64
    with pytest.raises(ChangesetError):
        parse_changeset(changeset_data(version=moved))


def test_record_and_latest_skip_corrupt_entries(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    store.append_custom(CHANGESET_KIND, {"bad": True})
    assert latest_changeset(store.entries()) is None
    store.append_custom(REVIEW_KIND, "not-an-object")
    assert latest_review(store.entries()) is None

    first = record_changeset(store, changeset_data(title="第一版"))
    second = record_changeset(store, changeset_data(title="第二版"))
    review = record_review(store, review_data(verdict="revise"))
    entries = store.entries()
    assert latest_changeset(entries) == second
    assert latest_review(entries) == review
    assert first != second


def test_record_rejects_invalid_data_without_appending(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    with pytest.raises(ChangesetError):
        record_changeset(store, changeset_data(title=""))
    with pytest.raises(ChangesetError):
        record_review(store, review_data(verdict="nope"))
    assert store.entries() == []


def test_stale_flips_when_version_or_requirement_source_changes(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    message = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
    requirement = requirement_from(store.entries())
    assert requirement is not None
    version = ChangeVersion(
        repo="/repo",
        branch="feat",
        base="HEAD",
        base_commit="abc",
        head="abc",
        digest="d" * 64,
    )
    record_changeset(store, changeset_data(source=message.id, version=version.to_dict()))
    record_review(store, review_data(source=message.id, version=version.to_dict()))
    entries = store.entries()

    fresh = current_records(entries, version.key, requirement.source)
    changeset = fresh["changeset"]
    review = fresh["review"]
    assert isinstance(changeset, dict) and isinstance(review, dict)
    assert changeset["stale"] is False
    assert review["stale"] is False
    assert changeset["title"] == "分页"

    moved_version = current_records(entries, "other-key", requirement.source)
    assert cast("dict[str, JsonValue]", moved_version["changeset"])["stale"] is True
    assert cast("dict[str, JsonValue]", moved_version["review"])["stale"] is True

    moved_requirement = current_records(entries, version.key, "other-source")
    assert cast("dict[str, JsonValue]", moved_requirement["changeset"])["stale"] is True
    assert cast("dict[str, JsonValue]", moved_requirement["review"])["stale"] is True

    empty = current_records([], version.key, requirement.source)
    assert empty == {"changeset": None, "review": None}


def test_version_key_is_stable_across_instances() -> None:
    first = ChangeVersion(
        repo="/repo", branch="feat", base="HEAD", base_commit="abc", head="abc", digest="d" * 64
    )
    second = ChangeVersion(
        repo="/repo", branch="feat", base="HEAD", base_commit="abc", head="abc", digest="d" * 64
    )
    changed = ChangeVersion(
        repo="/repo", branch="feat", base="HEAD", base_commit="abc", head="abc", digest="e" * 64
    )
    assert first.key == second.key
    assert first.key != changed.key
    requirement = Requirement(text="需求", source="e1", at="2026-01-01T00:00:00Z")
    assert requirement.to_dict() == {"text": "需求", "source": "e1", "at": "2026-01-01T00:00:00Z"}
