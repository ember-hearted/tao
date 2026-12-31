"""内置 PR 扩展: 提供获取、合并 PR 与管理对应 Worktree、会话的工具。

工具只在 PR 模式开启时出现在工具表里; 后端动作在 app.pr 中实现,
需要会话宿主提供 session_backend 与当前会话路径用于匹配和归档。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from agent.extensions import ExtensionAPI
from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)
from app import pr


class PrListTool:
    name = "pr_list"
    label = "列出 PR"
    description = (
        "List open pull requests with their head branch, linked Worktree, and linked "
        "development conversation. Returns a Markdown unordered list."
    )
    parameters = JsonSchemaObject(properties={})
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    prompt_snippet: str | None = (
        "pr_list: list open PRs with branches, worktrees, and conversations"
    )
    prompt_guidelines: str | None = (
        'Show PRs as a Markdown unordered list; start each item with "- ".'
    )

    def __init__(self, api: ExtensionAPI) -> None:
        self._api = api

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, on_update
        try:
            text = await asyncio.to_thread(
                pr.list_prs,
                Path(context.workspace_root()),
                self._api.session_backend,
            )
        except (OSError, ValueError) as error:
            return make_result(str(error), is_error=True)
        return make_result(text)


class PrMergeTool:
    name = "pr_merge"
    label = "合并 PR"
    description = (
        "Merge a pull request on the main branch with GitHub CLI. Call only after the user "
        "asks to merge that PR."
    )
    parameters = JsonSchemaObject(
        properties={
            "number": {
                "type": "integer",
                "minimum": 1,
                "description": "Pull request number",
            },
            "method": {
                "type": "string",
                "enum": ["merge", "squash", "rebase"],
                "description": "Merge method, defaults to merge",
            },
        },
        required=("number",),
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "exec"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "pr_merge: merge a PR on the main branch"
    prompt_guidelines: str | None = "Call pr_merge only after the user asks to merge that PR."

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, on_update
        raw_number = params.get("number")
        if not isinstance(raw_number, int) or isinstance(raw_number, bool) or raw_number <= 0:
            return make_result("number 必须是正整数", is_error=True)
        raw_method = params.get("method", "merge")
        if not isinstance(raw_method, str):
            return make_result("method 必须是 merge、squash 或 rebase", is_error=True)
        try:
            text = await asyncio.to_thread(
                pr.merge_pr, Path(context.workspace_root()), raw_number, raw_method
            )
        except (OSError, ValueError) as error:
            return make_result(str(error), is_error=True)
        return make_result(text)


class PrCleanupTool:
    name = "pr_cleanup"
    label = "清理 PR 资源"
    description = (
        "Archive the development conversation and/or remove the Worktree and merged local and "
        "remote branch for a handled PR. Call only after the user answers whether to archive "
        "the conversation and remove the Worktree."
    )
    parameters = JsonSchemaObject(
        properties={
            "number": {
                "type": "integer",
                "minimum": 1,
                "description": "Pull request number",
            },
            "branch": {
                "type": "string",
                "description": "Optional head branch, must match the merged PR for cleanup",
            },
            "archive_session": {
                "type": "boolean",
                "description": "Archive the linked development conversation",
            },
            "remove_worktree": {
                "type": "boolean",
                "description": "Remove the linked Worktree and its merged local and remote branch",
            },
        },
        required=("number", "archive_session", "remove_worktree"),
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "pr_cleanup: archive the PR conversation or remove its worktree"
    prompt_guidelines: str | None = (
        "Call pr_cleanup only after ask_user for both archive_session and remove_worktree."
    )

    def __init__(self, api: ExtensionAPI) -> None:
        self._api = api

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, on_update
        raw_number = params.get("number")
        if not isinstance(raw_number, int) or isinstance(raw_number, bool) or raw_number <= 0:
            return make_result("number 必须是正整数", is_error=True)
        raw_branch = params.get("branch")
        if raw_branch is not None and (not isinstance(raw_branch, str) or not raw_branch.strip()):
            return make_result("branch 必须是非空字符串", is_error=True)
        flags: list[bool] = []
        for key in ("archive_session", "remove_worktree"):
            value = params.get(key)
            if not isinstance(value, bool):
                return make_result(f"{key} 必须是布尔值", is_error=True)
            flags.append(value)
        try:
            text = await asyncio.to_thread(
                pr.cleanup_pr,
                Path(context.workspace_root()),
                self._api.session_backend,
                number=raw_number,
                branch=raw_branch.strip() if isinstance(raw_branch, str) else None,
                archive_session=flags[0],
                remove_worktree=flags[1],
                current_session=self._api.session_path,
                configure_worktree=context.wrap_argv is None,
            )
        except (OSError, ValueError) as error:
            return make_result(str(error), is_error=True)
        return make_result(text)


def activate(api: ExtensionAPI) -> None:
    api.register_tool(PrListTool(api))
    api.register_tool(PrMergeTool())
    api.register_tool(PrCleanupTool(api))
