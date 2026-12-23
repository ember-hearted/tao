"""内置 Changeset 扩展: 让会话产出带证据的结构化变更说明.

注册提示段 changeset_method、工具 changeset_evidence 与 changeset_record、
快捷动作 changeset-generate 和命令 changes. 扩展通过 api.session_entries()
读当前会话条目, 通过 api.append_record() 写入 tao.changeset 记录.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, cast

import app.changeset
from agent.extensions import (
    ExtensionAPI,
    QuickAction,
    QuickActionContext,
    RegisteredCommand,
    RegisteredSection,
)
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
from app.changeset import (
    CHANGESET_KIND,
    ChangesetError,
    Requirement,
    change_version,
    collect_evidence,
    current_records,
    parse_changeset,
    render_changeset,
    requirement_from,
)

_METHOD_TEXT = """变更说明写法:
- 先写用户可见的结果, 再写实现机制。
- 每条结论都绑定会话证据: 先用 changeset_evidence 取证据 id,
  再用 changeset_record 记录, 结果的 evidence 只引用这些 id。
- 没验证过的写 unknown, 不编造数字。
- 写清代价、复用的现有能力和范围外的改动。
- 说明症状、原因和修法, 不写逐步流水账。
- 短句, 去空话, 不用感叹号。
- 提交信息用 type(scope): subject。
- PR/MR 正文标题按顺序: ## Why、## What changed、## Scope、
  ## Tradeoffs、## Blast Radius、## Verification, 没有内容的段删掉。
- 提交信息与 PR/MR 正文由同一份已记录变更说明生成; 记录过期须重新生成后再发布。"""

_GENERATE_PROMPT = (
    "请为本次改动生成结构化变更说明。先调用 changeset_evidence 取会话证据 id, "
    "再调用 changeset_record 记录。写清用户可见的结果与实现机制, 以及代价、"
    "复用的现有能力和范围外的改动。结果只引用 changeset_evidence 返回的证据 id。"
    "没验证过的条目写 unknown, 不要编造数字。本轮不要修改项目文件。"
    "完成后简要总结, 并提示可用 /cmd changes 查看, 也可在评审台回看。"
)

_RECORD_PROPERTIES: dict[str, JsonValue] = {
    "title": {"type": "string", "description": "一句话标题"},
    "base": {
        "type": "string",
        "enum": ["worktree", "branch"],
        "description": "变更范围, 默认 worktree",
    },
    "outcomes": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "expected": {"type": "string"},
                "actual": {"type": "string"},
                "status": {"type": "string", "enum": ["pass", "fail", "unknown"]},
                "evidence": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    "implementation": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "string"}},
        },
    },
    "comparisons": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "before": {"type": "array", "items": {"type": "string"}},
                "after": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string"},
            },
        },
    },
    "costs": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "baseline": {"type": "string"},
                "current": {"type": "string"},
                "note": {"type": "string"},
            },
        },
    },
    "reuse": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "reused": {"type": "boolean"},
                "note": {"type": "string"},
            },
        },
    },
    "commit": {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": [
                    "",
                    "feat",
                    "fix",
                    "refactor",
                    "docs",
                    "test",
                    "chore",
                    "perf",
                    "ci",
                    "build",
                    "style",
                    "revert",
                ],
            },
            "scope": {"type": "string"},
            "subject": {"type": "string"},
        },
    },
    "impact": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "scope": {"type": "string", "enum": ["related", "extra", "unknown"]},
                "note": {"type": "string"},
            },
        },
    },
}

_RECORD_FIELDS = (
    "title",
    "commit",
    "outcomes",
    "implementation",
    "comparisons",
    "costs",
    "reuse",
    "impact",
)


class EvidenceTool:
    name = "changeset_evidence"
    label = "取变更证据"
    description = (
        "汇总当前会话里的测试命令与文件写入证据, 返回每条证据的 id、类型、标签、结果与详情."
    )
    parameters = JsonSchemaObject(properties={})
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "changeset_evidence: 取会话证据 id, 供 changeset_record 引用"
    prompt_guidelines: str | None = (
        "写变更说明前先调用 changeset_evidence 取证据 id, 只引用返回的 id"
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
        del tool_call_id, params, context, on_update
        rows = collect_evidence(self._api.session_entries())
        structured: JsonValue = cast("JsonValue", rows)
        return make_result(
            json.dumps(rows, ensure_ascii=False, indent=2),
            structured_content=structured,
        )


class RecordTool:
    name = "changeset_record"
    label = "记录变更说明"
    description = (
        "按当前版本与需求来源校验并保存一份结构化变更说明, 只引用 changeset_evidence 给出的证据 id."
    )
    parameters = JsonSchemaObject(properties=_RECORD_PROPERTIES, required=("title",))
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "changeset_record: 校验并保存本次变更说明"
    prompt_guidelines: str | None = (
        "变更说明先取 changeset_evidence, 再用 changeset_record 记录, 结果只引用返回的证据 id"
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
        api = self._api
        entries = api.session_entries()
        requirement = requirement_from(entries)
        if requirement is None:
            return make_result("当前会话没有可用的用户需求原文, 无法记录变更说明", is_error=True)
        raw_base = params.get("base")
        base = "worktree" if raw_base is None else raw_base
        if not isinstance(base, str):
            return make_result("base 应为 worktree 或 branch", is_error=True)
        try:
            version = await asyncio.to_thread(change_version, Path(context.workspace_root()), base)
        except (OSError, ValueError) as error:
            return make_result(f"无法计算当前版本: {error}", is_error=True)
        known = {
            cast(str, row["id"]): row
            for row in collect_evidence(entries)
            if isinstance(row.get("id"), str)
        }
        referenced: list[str] = []
        outcomes = params.get("outcomes")
        if isinstance(outcomes, list):
            for outcome in outcomes:
                if not isinstance(outcome, dict):
                    continue
                refs = outcome.get("evidence")
                if not isinstance(refs, list):
                    continue
                for ref in refs:
                    if isinstance(ref, str) and ref in known and ref not in referenced:
                        referenced.append(ref)
        data: dict[str, JsonValue] = {
            "version": version.to_dict(),
            "requirement_source": requirement.source,
            "evidence": cast("JsonValue", [known[ident] for ident in referenced]),
        }
        for key in _RECORD_FIELDS:
            if key in params:
                data[key] = params[key]
        try:
            parsed = parse_changeset(data)
        except ChangesetError as error:
            return make_result(str(error), is_error=True)
        api.append_record(CHANGESET_KIND, cast("JsonValue", parsed))
        version_block = parsed.get("version")
        version_key = cast(str, version_block.get("key")) if isinstance(version_block, dict) else ""
        title = parsed.get("title")
        return make_result(
            f"已记录变更说明「{title if isinstance(title, str) else ''}」, "
            f"版本 {version_key}。查看请用 /cmd changes。",
            structured_content=cast("JsonValue", parsed),
        )


def _quick_action_handler(ctx: QuickActionContext) -> None:
    ctx.send_message(_GENERATE_PROMPT)


def _changes_command(api: ExtensionAPI) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        base = args.strip() or "worktree"
        if base not in ("worktree", "branch"):
            return "用法: /cmd changes [worktree|branch]"
        try:
            version = await asyncio.to_thread(change_version, Path(api.cwd), base)
        except (OSError, ValueError) as error:
            return f"无法计算当前版本: {error}"
        entries = api.session_entries()
        requirement = requirement_from(entries)
        source = requirement.source if requirement is not None else ""
        records = current_records(entries, version.key, source)
        record = records.get("changeset")
        if not isinstance(record, dict):
            return "还没有记录变更说明。点击「生成变更说明」, 或让助手先取证据再记录。"
        stale = record.get("stale") is True
        return render_changeset(cast("dict[str, JsonValue]", record), requirement, stale=stale)

    return handler


async def _load_record(
    api: ExtensionAPI, args: str, usage: str
) -> tuple[dict[str, JsonValue] | None, Requirement | None, str]:
    base = args.strip() or "worktree"
    if base not in ("worktree", "branch"):
        return None, None, f"用法: {usage}"
    try:
        version = await asyncio.to_thread(change_version, Path(api.cwd), base)
    except (OSError, ValueError) as error:
        return None, None, f"无法计算当前版本: {error}"
    entries = api.session_entries()
    requirement = requirement_from(entries)
    source = requirement.source if requirement is not None else ""
    records = current_records(entries, version.key, source)
    record = records.get("changeset")
    if not isinstance(record, dict):
        return None, None, "还没有记录变更说明。点击「生成变更说明」, 或让助手先取证据再记录。"
    if record.get("stale") is True:
        return None, None, "变更说明已过期, 当前改动或需求已变化, 请重新生成变更说明后再发布。"
    return cast("dict[str, JsonValue]", record), requirement, ""


def _commit_command(api: ExtensionAPI) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, "/cmd commit [worktree|branch]")
        if record is None:
            return error
        return app.changeset.render_commit(record, requirement)

    return handler


def _pr_command(api: ExtensionAPI) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, "/cmd pr [worktree|branch]")
        if record is None:
            return error
        title = app.changeset.commit_subject(record)
        body = app.changeset.render_pr_body(record, requirement)
        try:
            return await asyncio.to_thread(app.changeset.publish_pr, Path(api.cwd), title, body)
        except OSError as exc:
            return f"创建 PR 失败: {exc}"

    return handler


def _mr_command(api: ExtensionAPI) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, "/cmd mr [worktree|branch]")
        if record is None:
            return error
        title = app.changeset.commit_subject(record)
        body = app.changeset.render_pr_body(record, requirement)
        try:
            return await asyncio.to_thread(app.changeset.publish_mr, Path(api.cwd), title, body)
        except OSError as exc:
            return f"创建 MR 失败: {exc}"

    return handler


def activate(api: ExtensionAPI) -> None:
    api.register_section(RegisteredSection(name="changeset_method", order=1250, text=_METHOD_TEXT))
    api.register_tool(EvidenceTool(api))
    api.register_tool(RecordTool(api))
    api.register_quick_action(
        QuickAction(
            id="changeset-generate",
            label="生成变更说明",
            kind="button",
            description="让助手先取会话证据, 再记录一份结构化变更说明",
            handler=_quick_action_handler,
        )
    )
    api.register_command(
        RegisteredCommand(
            name="changes",
            description="查看本次变更说明",
            handler=_changes_command(api),
        )
    )
    api.register_command(
        RegisteredCommand(
            name="commit",
            description="从变更说明生成提交信息",
            handler=_commit_command(api),
        )
    )
    api.register_command(
        RegisteredCommand(
            name="pr",
            description="从变更说明创建或更新 GitHub PR",
            handler=_pr_command(api),
        )
    )
    api.register_command(
        RegisteredCommand(
            name="mr",
            description="从变更说明创建或更新 GitLab MR",
            handler=_mr_command(api),
        )
    )
