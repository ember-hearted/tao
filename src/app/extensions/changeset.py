"""内置 Changeset 扩展: 让会话产出带证据的变更说明与独立评审.

注册提示段 changeset_method、工具 changeset_evidence、changeset_record 与
review_record, 以及命令 changes、commit、pr、mr、review 与统一入口 changeset.
手动操作走评审台「变更评审」或 /cmd changeset. 设置 changeset_auto 打开后,
成功的 PR 创建会触发后台子代理生成变更说明并做独立评审, 主代理不收到注入
提示. 扩展通过 api.session_entries() 读当前会话条目, 通过
api.append_record() 写入 tao.changeset 与 tao.review 记录.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, cast

import app.changeset
from agent.extensions import (
    ExtensionAPI,
    RegisteredCommand,
    RegisteredSection,
)
from agent.loop import AfterToolCallContext, AfterToolCallHook
from ai.message import JsonValue, TextContent
from ai.tool import (
    AbortHandle,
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
    REVIEW_KIND,
    ChangesetError,
    Requirement,
    change_version,
    changeset_task_prompt,
    collect_evidence,
    current_records,
    is_fresh_record,
    is_pr_create_command,
    parse_changeset,
    parse_review,
    pr_url_from_output,
    render_changeset,
    render_review,
    requirement_from,
)
from app.settings import changeset_auto_config

_METHOD_TEXT = """Changeset writing rules:
- State user-visible outcomes first, then the implementation mechanism.
- Bind every claim to session evidence: first call changeset_evidence to get evidence ids, then \
record with changeset_record; evidence in results may cite only those ids.
- Write unknown for anything not verified; do not invent numbers.
- State costs, existing capabilities reused, and out-of-scope changes.
- Explain symptom, cause, and fix; do not write a step-by-step log.
- Use short sentences, cut filler, and avoid exclamation marks.
- Commit messages use type(scope): subject.
- PR/MR body headings in order: ## Why, ## What changed, ## Scope, ## Tradeoffs, ## Blast Radius, \
## Verification; drop empty sections.
- The commit message and PR/MR body are generated from the same recorded changeset; if the record \
is stale, regenerate it before publishing.
- Review is independent of development notes: verify git changes, requirements, and evidence \
yourself and do not reuse the development notes' conclusions; when a finding contradicts the \
changeset, state it directly in the finding, and cite only ids returned by changeset_evidence; \
record the verdict and findings with review_record.
- Manual actions use the review board's "Changeset review" or /cmd changeset; when changeset_auto \
is enabled, creating a PR automatically generates the changeset and runs an independent review."""

_MISSING_CHANGESET = "还没有记录变更说明。评审台「变更评审」可生成变更说明, 或让助手先取证据记录。"

_RECORD_PROPERTIES: dict[str, JsonValue] = {
    "title": {"type": "string", "description": "One-line title"},
    "base": {
        "type": "string",
        "enum": ["worktree", "branch"],
        "description": "Change scope, defaults to worktree",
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

_REVIEW_PROPERTIES: dict[str, JsonValue] = {
    "base": {
        "type": "string",
        "enum": ["worktree", "branch"],
        "description": "Change scope, defaults to worktree",
    },
    "verdict": {
        "type": "string",
        "enum": ["accept", "revise", "reject"],
        "description": "Review verdict",
    },
    "reason": {"type": "string", "description": "Reason for the verdict"},
    "findings": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                "title": {"type": "string"},
                "detail": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["severity"],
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
        "Collect test command and file write evidence from this session, returning each "
        "evidence item's id, type, label, result, and details."
    )
    parameters = JsonSchemaObject(properties={})
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    prompt_snippet: str | None = (
        "changeset_evidence: get session evidence ids for changeset_record to cite"
    )
    prompt_guidelines: str | None = (
        "Call changeset_evidence for evidence ids before writing a changeset; "
        "cite only the returned ids."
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
        "Validate and save a structured changeset for the current version and requirement "
        "source, citing only evidence ids given by changeset_evidence."
    )
    parameters = JsonSchemaObject(properties=_RECORD_PROPERTIES, required=("title",))
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "changeset_record: validate and save this changeset"
    prompt_guidelines: str | None = (
        "Call changeset_evidence first, then record with changeset_record; "
        "cite only returned evidence ids."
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
            f'Recorded changeset "{title if isinstance(title, str) else ""}", '
            f"version {version_key}. View with /cmd changes.",
            structured_content=cast("JsonValue", parsed),
        )


class ReviewRecordTool:
    name = "review_record"
    label = "记录独立评审"
    description = (
        "Validate and save independent review conclusions and findings for the current "
        "version and requirement source, citing only evidence ids returned by "
        "changeset_evidence."
    )
    parameters = JsonSchemaObject(properties=_REVIEW_PROPERTIES, required=("verdict",))
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = (
        "review_record: validate and save the independent review's verdict and findings"
    )
    prompt_guidelines: str | None = (
        "In independent review, get evidence first, then record; when a finding contradicts "
        "the changeset, state it directly; cite only returned ids."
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
            return make_result("当前会话没有可用的用户需求原文, 无法记录评审", is_error=True)
        raw_base = params.get("base")
        base = "worktree" if raw_base is None else raw_base
        if not isinstance(base, str):
            return make_result("base 应为 worktree 或 branch", is_error=True)
        known = {
            cast(str, row["id"])
            for row in collect_evidence(entries)
            if isinstance(row.get("id"), str)
        }
        raw_findings = params.get("findings")
        unknown: list[str] = []
        if isinstance(raw_findings, list):
            for row in raw_findings:
                if not isinstance(row, dict):
                    continue
                refs = row.get("evidence")
                if not isinstance(refs, list):
                    continue
                for ref in refs:
                    if not isinstance(ref, str) or ref not in known:
                        unknown.append(str(ref))
        if unknown:
            return make_result(
                f"证据 id 不在 changeset_evidence 的返回里: {', '.join(unknown)}", is_error=True
            )
        try:
            version = await asyncio.to_thread(change_version, Path(context.workspace_root()), base)
        except (OSError, ValueError) as error:
            return make_result(f"无法计算当前版本: {error}", is_error=True)
        data: dict[str, JsonValue] = {
            "version": version.to_dict(),
            "requirement_source": requirement.source,
            "verdict": params.get("verdict"),
            "reason": params.get("reason"),
            "findings": raw_findings,
        }
        try:
            parsed = parse_review(data)
        except ChangesetError as error:
            return make_result(str(error), is_error=True)
        api.append_record(REVIEW_KIND, cast("JsonValue", parsed))
        version_block = parsed.get("version")
        version_key = cast(str, version_block.get("key")) if isinstance(version_block, dict) else ""
        verdict = parsed.get("verdict")
        return make_result(
            f"Recorded review: {verdict if isinstance(verdict, str) else ''}, "
            f"version {version_key}. View with /cmd review.",
            structured_content=cast("JsonValue", parsed),
        )


async def _spawn_auto_flow(api: ExtensionAPI, base: str) -> None:
    """按当前记录状态启动后台评审子代理; 设置关闭或记录已齐全时跳过."""
    if not changeset_auto_config():
        return
    entries = api.session_entries()
    requirement = requirement_from(entries)
    if requirement is None:
        return
    version = await asyncio.to_thread(change_version, Path(api.cwd), base)
    records = current_records(entries, version.key, requirement.source)
    changeset_fresh = is_fresh_record(records.get("changeset"))
    review_fresh = is_fresh_record(records.get("review"))
    if changeset_fresh and review_fresh:
        return
    prompt = changeset_task_prompt(base, review_only=changeset_fresh, prefix="PR created. ")
    await api.spawn_subagent(prompt)


def _after_tool_call(api: ExtensionAPI) -> AfterToolCallHook:
    async def handler(context: AfterToolCallContext, signal: AbortHandle) -> None:
        del signal
        if context.is_error or context.tool_call.name != "bash":
            return None
        try:
            if not is_pr_create_command(context.args.get("command")):
                return None
            output = "\n".join(
                block.text for block in context.result.content if isinstance(block, TextContent)
            )
            if pr_url_from_output(output) is None:
                return None
            await _spawn_auto_flow(api, "branch")
        except Exception:
            # 钩子异常不能替换主代理的工具结果, 自动流程失败按跳过处理.
            return None
        return None

    return handler


def _changes_command(
    api: ExtensionAPI, usage: str = "/cmd changes [worktree|branch]"
) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        base = args.strip() or "worktree"
        if base not in ("worktree", "branch"):
            return f"用法: {usage}"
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
            return _MISSING_CHANGESET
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
        return None, None, _MISSING_CHANGESET
    if record.get("stale") is True:
        return None, None, "变更说明已过期, 当前改动或需求已变化, 请重新生成变更说明后再发布。"
    return cast("dict[str, JsonValue]", record), requirement, ""


def _commit_command(
    api: ExtensionAPI, usage: str = "/cmd commit [worktree|branch]"
) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, usage)
        if record is None:
            return error
        return app.changeset.render_commit(record, requirement)

    return handler


def _pr_command(
    api: ExtensionAPI, usage: str = "/cmd pr [worktree|branch]"
) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, usage)
        if record is None:
            return error
        title = app.changeset.commit_subject(record)
        body = app.changeset.render_pr_body(record, requirement)
        try:
            result = await asyncio.to_thread(app.changeset.publish_pr, Path(api.cwd), title, body)
        except OSError as exc:
            return f"创建 PR 失败: {exc}"
        with contextlib.suppress(Exception):
            await _spawn_auto_flow(api, args.strip() or "worktree")
        return result

    return handler


def _mr_command(
    api: ExtensionAPI, usage: str = "/cmd mr [worktree|branch]"
) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        record, requirement, error = await _load_record(api, args, usage)
        if record is None:
            return error
        title = app.changeset.commit_subject(record)
        body = app.changeset.render_pr_body(record, requirement)
        try:
            return await asyncio.to_thread(app.changeset.publish_mr, Path(api.cwd), title, body)
        except OSError as exc:
            return f"创建 MR 失败: {exc}"

    return handler


def _review_command(
    api: ExtensionAPI, usage: str = "/cmd review [worktree|branch]"
) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        base = args.strip() or "worktree"
        if base not in ("worktree", "branch"):
            return f"用法: {usage}"
        try:
            version = await asyncio.to_thread(change_version, Path(api.cwd), base)
        except (OSError, ValueError) as error:
            return f"无法计算当前版本: {error}"
        entries = api.session_entries()
        requirement = requirement_from(entries)
        source = requirement.source if requirement is not None else ""
        records = current_records(entries, version.key, source)
        review = records.get("review")
        if not isinstance(review, dict):
            return "还没有评审记录。在评审台点击「变更评审」做独立评审, 或让助手核对改动后记录。"
        stale = review.get("stale") is True
        return render_review(cast("dict[str, JsonValue]", review), requirement, stale=stale)

    return handler


_CHANGESET_USAGE = "用法: /cmd changeset [show|commit|pr|mr|review] [worktree|branch]"


def _changeset_command(api: ExtensionAPI) -> Callable[[str], Awaitable[str]]:
    async def handler(args: str) -> str:
        parts = args.split()
        if not parts:
            action, base = "show", ""
        elif parts[0] in ("worktree", "branch"):
            if len(parts) != 1:
                return _CHANGESET_USAGE
            action, base = "show", parts[0]
        elif len(parts) == 1:
            action, base = parts[0], ""
        elif len(parts) == 2:
            action, base = parts
        else:
            return _CHANGESET_USAGE
        usage = f"/cmd changeset {action} [worktree|branch]"
        if action in ("show", "changes"):
            return await _changes_command(api, usage)(base)
        if action == "commit":
            return await _commit_command(api, usage)(base)
        if action == "pr":
            return await _pr_command(api, usage)(base)
        if action == "mr":
            return await _mr_command(api, usage)(base)
        if action == "review":
            return await _review_command(api, usage)(base)
        return _CHANGESET_USAGE

    return handler


def activate(api: ExtensionAPI) -> None:
    api.register_section(RegisteredSection(name="changeset_method", order=1250, text=_METHOD_TEXT))
    api.register_tool(EvidenceTool(api))
    api.register_tool(RecordTool(api))
    api.register_tool(ReviewRecordTool(api))
    api.on("after_tool_call", _after_tool_call(api))
    api.register_command(
        RegisteredCommand(
            name="changeset",
            description="变更说明与评审的统一入口",
            handler=_changeset_command(api),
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
    api.register_command(
        RegisteredCommand(
            name="review",
            description="查看独立评审结果",
            handler=_review_command(api),
        )
    )
