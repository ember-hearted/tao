from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent.permissions import (
    APPROVAL_MODES,
    PRIMARY_MODES,
    ApprovalMode,
    Permissions,
    normalize_approval,
)
from agent.review import ReviewDecision, ReviewResult, ReviewRisk
from agent.rules import RuleCall, RuleDecision, RulePipeline, WriteBoundaryRule
from ai.path import PathContext
from ai.tool import ToolCategory
from app.web.interactions import WebInteraction


def verdict(
    risk: ReviewRisk, decision: ReviewDecision, reason: str = "", failed: bool = False
) -> ReviewResult:
    return ReviewResult(risk=risk, decision=decision, reason=reason, failed=failed)


def test_modes() -> None:
    assert Permissions().mode == "ask"
    assert PRIMARY_MODES == ("read-only", "workspace-write", "bypass", "auto-review")
    assert set(APPROVAL_MODES) == {*PRIMARY_MODES, "ask", "allow"}
    assert normalize_approval("full-access") == "bypass"
    assert normalize_approval("danger-full-access") == "bypass"
    assert normalize_approval("bypass") == "bypass"
    assert normalize_approval("invalid") is None
    assert normalize_approval(None) is None


@pytest.mark.parametrize("mode", APPROVAL_MODES)
def test_denials_win(mode: ApprovalMode, tmp_path: Path) -> None:
    class Block:
        def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
            return "deny", "blocked"

    path = PathContext.from_cwd(str(tmp_path))
    confirm = AsyncMock(return_value=True)
    review = AsyncMock(return_value=verdict("low", "allow"))
    policy = Permissions(
        mode=mode, confirm=confirm, rules=RulePipeline((WriteBoundaryRule(), Block()))
    )
    assert (
        asyncio.run(policy.authorize("read", "read", {"path": "../x"}, path, review=review))
        == "blocked"
    )
    named = Permissions(mode=mode, approvals={"read": "deny"}, confirm=confirm)
    assert asyncio.run(named.authorize("read", "read", {}, path, review=review))
    confirm.assert_not_called()
    review.assert_not_called()


def test_full_access(tmp_path: Path) -> None:
    policy = Permissions(mode="bypass")
    path = PathContext.from_cwd(str(tmp_path))
    assert asyncio.run(policy.authorize("write", "edit", {"path": "../x"}, path)) is None
    assert asyncio.run(policy.authorize("exec", "bash", {"command": "cat .env"}, path)) is None
    with pytest.raises(ValueError):
        Permissions(mode=cast(ApprovalMode, "full-access"))
    with pytest.raises(ValueError):
        Permissions(mode=cast(ApprovalMode, "danger-full-access"))


@pytest.mark.parametrize("category,name", [("read", "read"), ("write", "edit"), ("exec", "remote")])
def test_review_low_and_medium_allow_without_confirm(
    category: ToolCategory, name: str, tmp_path: Path
) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    review = AsyncMock(
        side_effect=[
            verdict("low", "allow"),
            verdict("medium", "allow"),
            verdict("medium", "deny", "越权"),
        ]
    )
    confirm = AsyncMock(return_value=True)
    policy = Permissions(mode="auto-review", confirm=confirm)
    for expected in (True, True, False):
        denied = asyncio.run(
            policy.authorize(category, name, {"path": "../x"}, path, review=review)
        )
        assert (denied is None) is expected
    assert review.await_count == 3
    confirm.assert_not_called()


def test_review_high_risk_asks_user_only(tmp_path: Path) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    review = AsyncMock(
        side_effect=[
            verdict("high", "deny", "泄密风险"),
            verdict("high", "deny", "泄密风险"),
            verdict("high", "deny", "泄密风险"),
        ]
    )
    confirm = AsyncMock(side_effect=[True, False, RuntimeError("busy")])
    policy = Permissions(mode="auto-review", confirm=confirm)
    assert asyncio.run(policy.authorize("read", "read", {}, path, review=review)) is None
    assert asyncio.run(policy.authorize("read", "read", {}, path, review=review)) == (
        "用户拒绝对 read 的执行"
    )
    with pytest.raises(RuntimeError, match="busy"):
        asyncio.run(policy.authorize("read", "read", {}, path, review=review))
    assert confirm.await_count == 3


@pytest.mark.parametrize(
    ("verdicts", "expected"),
    [
        ([verdict("medium", "deny", "越权")], "越权"),
        ([verdict("high", "allow", "无效")], ""),
        ([verdict("high", "deny", "模型失败", failed=True)], "模型失败"),
        ([verdict("low", "allow", failed=True)], "自动审批失败"),
    ],
)
def test_review_failures_and_denials_fail_closed(
    verdicts: list[ReviewResult], expected: str, tmp_path: Path
) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    review = AsyncMock(side_effect=verdicts)
    confirm = AsyncMock(return_value=True)
    denied = asyncio.run(
        Permissions(mode="auto-review", confirm=confirm).authorize(
            "write", "write", {"path": "../x"}, path, review=review
        )
    )
    assert denied and denied.startswith("AUTO_REVIEW_DENIED:")
    assert expected in denied
    confirm.assert_not_called()


@pytest.mark.parametrize("web", [True, False])
def test_unattended_high_risk_denial(web: bool, tmp_path: Path) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    review = AsyncMock(return_value=verdict("high", "deny", "需要确认"))
    policy = Permissions(mode="auto-review", confirm=WebInteraction().confirm if web else None)
    denied = asyncio.run(policy.authorize("write", "write", {"path": "../x"}, path, review=review))
    assert denied and "AUTO_REVIEW_DENIED" in denied
    assert "需要确认" in denied and "没有确认通道" in denied


@pytest.mark.parametrize("cause", ["未配置自动审批", "自动审批拒绝", "自动审批异常"])
def test_review_failure_never_asks(cause: str, tmp_path: Path) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    confirm = AsyncMock(return_value=True)
    review = None
    if cause == "自动审批拒绝":
        review = AsyncMock(return_value=verdict("medium", "deny"))
    elif cause == "自动审批异常":
        review = AsyncMock(side_effect=RuntimeError("private"))
    denied = asyncio.run(
        Permissions(mode="auto-review", confirm=confirm).authorize(
            "read", "read", {}, path, review=review
        )
    )
    assert denied and "AUTO_REVIEW_DENIED" in denied and cause in denied
    assert "private" not in denied
    confirm.assert_not_called()


def test_bool_review_is_supported() -> None:
    review = AsyncMock(side_effect=[True, False])
    policy = Permissions(mode="auto-review")
    assert asyncio.run(policy.authorize("read", "read", {}, review=review)) is None
    denied = asyncio.run(policy.authorize("read", "read", {}, review=review))
    assert denied and denied.startswith("AUTO_REVIEW_DENIED:")
