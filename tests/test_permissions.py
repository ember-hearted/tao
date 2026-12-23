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
from agent.rules import RuleCall, RuleDecision, RulePipeline, WriteBoundaryRule
from ai.path import PathContext
from ai.tool import ToolCategory
from app.web.interactions import WebInteraction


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
    review = AsyncMock(return_value=True)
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
def test_review_per_call(category: ToolCategory, name: str, tmp_path: Path) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    review = AsyncMock(side_effect=[True, False, RuntimeError("private")])
    confirm = AsyncMock(side_effect=[True, False, True])
    policy = Permissions(mode="auto-review", approvals={name: "allow"}, confirm=confirm)
    for expected in (True, True, False):
        denied = asyncio.run(
            policy.authorize(category, name, {"path": "../x"}, path, review=review)
        )
        assert (denied is None) is expected
    assert asyncio.run(policy.authorize(category, name, {}, path)) is None
    assert review.await_count == 3
    assert confirm.await_count == 3


@pytest.mark.parametrize("web", [True, False])
@pytest.mark.parametrize("cause", ["未配置自动审核", "自动审核拒绝", "自动审核异常"])
def test_unattended_review_denial(web: bool, cause: str) -> None:
    policy = Permissions(mode="auto-review", confirm=WebInteraction().confirm if web else None)
    review = None
    if cause == "自动审核拒绝":
        review = AsyncMock(return_value=False)
    elif cause == "自动审核异常":
        review = AsyncMock(side_effect=RuntimeError("private"))
    denied = asyncio.run(policy.authorize("read", "read", {}, review=review))
    assert denied and "AUTO_REVIEW_DENIED" in denied and cause in denied
    assert "没有确认通道" in denied and "private" not in denied


def test_unrelated_confirmation_error_is_not_an_absent_channel() -> None:
    confirm = AsyncMock(side_effect=RuntimeError("busy"))
    with pytest.raises(RuntimeError, match="busy"):
        asyncio.run(Permissions(mode="auto-review", confirm=confirm).authorize("read", "read", {}))
