from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.session import SessionStore
from ai.message import SystemMessage, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.agents import build_general_agent, builtin_extensions_dir
from app.changeset import CHANGESET_KIND, REVIEW_KIND, change_version
from app.profiles.default import build_profile
from app.reviewer import Stage, next_stage, review_language, run_review, verify_records

needs_git = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")


def make_repo(root: Path) -> Path:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    root.mkdir(parents=True)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    for args in (
        ("init", "-b", "main"),
        ("add", "."),
        ("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "base"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True, env=env, capture_output=True)
    (root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    return root


def test_review_language_follows_the_latest_real_user_turn(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path))
    store.append_message(UserMessage(content="Add pagination", timestamp=0))
    assert review_language("auto", store.branch()) == "en"
    assert review_language("zh", store.branch()) == "zh"
    store.append_message(UserMessage(content="也要支持跳到末页", timestamp=1))
    store.append_message(UserMessage(content="source=subagent done", timestamp=2))
    assert review_language("auto", store.branch()) == "zh"
    assert review_language("en", store.branch()) == "en"


def test_stages_follow_the_tool_that_finishes() -> None:
    assert next_stage("changeset_evidence", review_only=False) == "changeset"
    assert next_stage("changeset_evidence", review_only=True) == "review"
    assert next_stage("changeset_record", review_only=False) == "review"
    assert next_stage("review_record", review_only=False) == "done"
    assert next_stage("bash", review_only=False) is None
    assert next_stage("review_record", review_only=False, stage="changeset") is None
    assert next_stage("changeset_evidence", review_only=True, stage="done") is None
    assert next_stage("changeset_record", review_only=True, stage="review") is None


def test_verify_records_requires_fresh_changeset_and_review(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    store = SessionStore(tmp_path / "session.jsonl", cwd=str(repo))
    store.append_message(UserMessage(content="给文件加一行", timestamp=0))
    entries = store.branch()
    assert (
        verify_records(entries, repo, "worktree", review_only=False)
        == "评审员没有留下最新的变更说明"
    )

    version = change_version(repo, "worktree")
    source = entries[0].id  # type: ignore[union-attr]
    store.append_custom(
        CHANGESET_KIND,
        {
            "version": version.to_dict(),
            "requirement_source": source,
            "title": "加一行",
        },
    )
    entries = store.branch()
    assert (
        verify_records(entries, repo, "worktree", review_only=False)
        == "评审员没有留下最新的评审结论"
    )
    assert (
        verify_records(entries, repo, "worktree", review_only=True)
        == "评审员没有留下最新的评审结论"
    )

    store.append_custom(
        REVIEW_KIND,
        {
            "version": version.to_dict(),
            "requirement_source": source,
            "verdict": "accept",
            "reason": "看不出来问题",
        },
    )
    entries = store.branch()
    assert verify_records(entries, repo, "worktree", review_only=False) is None
    assert verify_records(entries, repo, "worktree", review_only=True) is None

    (repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    entries = store.branch()
    assert (
        verify_records(entries, repo, "worktree", review_only=False)
        == "评审员没有留下最新的变更说明"
    )


def _review_stream() -> FauxStream:
    evidence = ToolCall(id="call-evidence", name="changeset_evidence", arguments={})
    record = ToolCall(
        id="call-record",
        name="changeset_record",
        arguments={
            "title": "加一行",
            "goal": "让文件多一行",
            "outcomes": [
                {
                    "name": "多出一行",
                    "expected": "a.txt 两行",
                    "actual": "工作区改了两行",
                    "status": "unknown",
                }
            ],
            "implementation": {"summary": "改文件", "steps": ["写入一行", "核对差异"]},
        },
    )
    review = ToolCall(
        id="call-review",
        name="review_record",
        arguments={"verdict": "accept", "reason": "改动与需求一致"},
    )
    return FauxStream(
        [
            FauxStep(tool_calls=(evidence,), stop_reason="toolUse"),
            FauxStep(
                tool_calls=(ToolCall(id="bad", name="changeset_record", arguments={}),),
                stop_reason="toolUse",
            ),
            FauxStep(tool_calls=(record,), stop_reason="toolUse"),
            FauxStep(
                tool_calls=(ToolCall(id="repeat", name="changeset_evidence", arguments={}),),
                stop_reason="toolUse",
            ),
            FauxStep(tool_calls=(review,), stop_reason="toolUse"),
            FauxStep(text="评审完成。"),
        ]
    )


@needs_git
def test_run_review_reports_stages_and_writes_records(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    store = SessionStore(tmp_path / "session.jsonl", cwd=str(repo))
    store.append_message(UserMessage(content="给文件加一行", timestamp=0))
    stream = _review_stream()
    agent = build_general_agent(
        profile=build_profile(),
        stream=stream,
        provider="faux",
        model="faux-1",
        cwd=str(repo),
        approval="allow",
        extensions=[str(builtin_extensions_dir())],
        session=store,
    )
    stages: list[Stage] = []
    stage_requests: list[int] = []

    def report(stage: Stage) -> None:
        stages.append(stage)
        stage_requests.append(len(stream.requests))

    asyncio.run(
        run_review(
            agent,
            provider="faux",
            model="faux-1",
            base="worktree",
            review_only=False,
            on_stage=report,
        )
    )
    assert stages == ["evidence", "changeset", "review", "done"]
    assert stage_requests == [0, 1, 3, 5]
    assert verify_records(store.branch(), repo, "worktree", review_only=False) is None
    system = stream.requests[0].messages[0]
    assert isinstance(system, SystemMessage)
    preamble = (system.sections or {}).get("preamble") or ""
    assert "built-in changeset reviewer" in preamble
    assert "Chinese" in ((system.sections or {}).get("output_language") or "")
    assert "Chinese" in preamble
    tool_names = {tool.name for tool in stream.requests[0].tools or []}
    assert {"changeset_evidence", "changeset_record", "review_record", "bash", "read"} <= tool_names
    assert "write" not in tool_names and "edit" not in tool_names
