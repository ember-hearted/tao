"""评审台的内置评审员: 固定系统提示与固定工具集, 不接主对话上下文.

只读改动与证据, 把变更说明和独立评审写进当前会话条目; 不开放写文件工具.
阶段由评审员调用的工具推导, 供评审台显示生成进度.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from agent.entry import SessionEntry
from agent.permissions import Permissions
from agent.runtime import Runtime
from ai.event import ToolExecutionEnd
from ai.tool import Tool
from workspace.tools.bash import BashTool
from workspace.tools.find import FindTool
from workspace.tools.grep import GrepTool
from workspace.tools.ls import LsTool
from workspace.tools.read import ReadTool

from .changeset import (
    METHOD_TEXT,
    change_version,
    changeset_task_prompt,
    current_records,
    is_fresh_record,
    requirement_from,
)

type Stage = Literal["evidence", "changeset", "review", "done"]

_RECORD_TOOLS = ("changeset_evidence", "changeset_record", "review_record")
_SYSTEM = (
    """You are the built-in changeset reviewer. You inspect the current change \
read-only and record the changeset and an independent review for the session.

"""
    + METHOD_TEXT
)


def next_stage(tool_name: str, *, review_only: bool) -> Stage | None:
    """评审员调用的工具把阶段推到哪; 没推进返回 None."""
    if tool_name == "changeset_evidence":
        return "review" if review_only else "changeset"
    if tool_name == "changeset_record":
        return "review"
    if tool_name == "review_record":
        return "done"
    return None


def _tools(runtime: Runtime) -> dict[str, Tool]:
    tools: dict[str, Tool] = {}
    registry = runtime.extensions
    available = registry.tools() if registry is not None else {}
    for name in _RECORD_TOOLS:
        tool = available.get(name)
        if tool is not None:
            tools[name] = tool
    for tool in (ReadTool(), GrepTool(), FindTool(), LsTool(), BashTool()):
        tools[tool.name] = tool
    return tools


def build_reviewer(runtime: Runtime, *, provider: str, model: str) -> Runtime:
    """按会话模型装配内置评审员: 固定提示, 固定工具集, 不带主对话历史."""
    tools = _tools(runtime)
    permissions = Permissions(mode="ask", approvals={name: "allow" for name in tools})
    return Runtime(
        stream=runtime.stream,
        provider=provider,
        model=model,
        cwd=runtime.cwd,
        system=_SYSTEM,
        tools=tools,
        permissions=permissions,
        thinking_level=runtime.thinking_level,
        context_window=runtime.context_window,
        output_language=runtime.output_language,
    )


def verify_records(
    entries: Sequence[SessionEntry], cwd: Path, base: str, *, review_only: bool
) -> str | None:
    """收尾后核对: 缺新鲜变更说明或评审时返回原因, 齐全返回 None."""
    requirement = requirement_from(entries)
    if requirement is None:
        return "当前会话没有可用的用户需求原文"
    try:
        version = change_version(cwd, base)
    except (OSError, ValueError) as error:
        return f"无法读取变更版本: {error}"
    records = current_records(entries, version.key, requirement.source)
    if not review_only and not is_fresh_record(records.get("changeset")):
        return "评审员没有留下最新的变更说明"
    if not is_fresh_record(records.get("review")):
        return "评审员没有留下最新的评审结论"
    return None


async def run_review(
    runtime: Runtime,
    *,
    provider: str,
    model: str,
    base: str,
    review_only: bool,
    on_stage: Callable[[Stage], None] | None = None,
) -> None:
    """跑一次内置评审并等它收尾; 是否产出记录由调用方核对."""
    reviewer = build_reviewer(runtime, provider=provider, model=model)
    prompt = changeset_task_prompt(base, review_only=review_only)
    stage: Stage = "evidence"
    if on_stage is not None:
        on_stage(stage)
    async for event in reviewer.run(prompt):
        if not isinstance(event, ToolExecutionEnd):
            continue
        following = next_stage(event.tool_name, review_only=review_only)
        if following is None or following == stage:
            continue
        stage = following
        if on_stage is not None:
            on_stage(stage)


__all__ = (
    "Stage",
    "build_reviewer",
    "next_stage",
    "run_review",
    "verify_records",
)
