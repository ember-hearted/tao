"""内置 Changeset 扩展: 让会话产出带证据的变更说明与独立评审.

注册提示段 changeset_method、工具 changeset_evidence、changeset_record 与
review_record、快捷动作 changeset-generate 与 review-run, 以及命令
changes、commit、pr、mr、review 与统一入口 changeset. 设置 changeset_auto
打开后, 成功的 PR 创建会触发后台子代理生成变更说明并做独立评审, 主代理
不收到注入提示. 扩展通过 api.session_entries() 读当前会话条目, 通过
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
    QuickAction,
    QuickActionContext,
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
    collect_evidence,
    current_records,
    is_pr_create_command,
    parse_changeset,
    parse_review,
    pr_url_from_output,
    render_changeset,
    render_review,
    requirement_from,
)
from app.settings import changeset_auto_config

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
- 提交信息与 PR/MR 正文由同一份已记录变更说明生成; 记录过期须重新生成后再发布。
- 评审独立于开发说明: 自己核对 git 改动、需求与证据, 不复用开发说明的结论;
  发现与变更说明矛盾时在 finding 里指出, 证据只引用 changeset_evidence 返回的 id;
  结论与发现用 review_record 记录。
- 手动操作用 /cmd changeset; 设置 changeset_auto 打开后, 创建 PR 会自动生成变更说明并做独立评审。"""

_GENERATE_PROMPT = (
    "请为本次改动生成结构化变更说明。先调用 changeset_evidence 取会话证据 id, "
    "再调用 changeset_record 记录。写清用户可见的结果与实现机制, 以及代价、"
    "复用的现有能力和范围外的改动。结果只引用 changeset_evidence 返回的证据 id。"
    "没验证过的条目写 unknown, 不要编造数字。本轮不要修改项目文件。"
    "完成后简要总结, 并提示可用 /cmd changes 查看, 也可在评审台回看。"
)

_REVIEW_PROMPT = (
    "请独立评审当前改动。不要相信已记录的开发变更说明的结论, 自己检查 git 改动、"
    "原始需求与会话证据, 核对实现、复用和范围。先用 changeset_evidence 取证据 id, "
    "再用 review_record 记录结论与发现。开发说明与事实矛盾时在 finding 里直接指出; "
    "没验证的写清楚, 不要编造证据或数字。本轮不要修改项目文件。"
    "完成后简述结论, 并提示可用 /cmd review 与评审台查看。"
)


def _auto_review_prompt(base: str) -> str:
    return (
        f"PR 已创建。请按范围 base={base} 独立评审当前改动。"
        "不要相信已记录的开发变更说明的结论, 自己核对 git 改动、原始需求与会话证据。"
        "先调用 changeset_evidence 取证据 id, 再用 review_record 记录结论与发现, "
        f'base: "{base}", 证据只引用 changeset_evidence 返回的 id。'
        "开发说明与事实矛盾时在 finding 里直接指出; 没验证的写清楚, 不要编造证据或数字。"
        "本轮不要修改项目文件。完成后简要总结, 并提示可用 /cmd changeset 查看。"
    )


def _auto_flow_prompt(base: str) -> str:
    return (
        f"PR 已创建。请按范围 base={base} 完成变更说明与独立评审。"
        "先调用 changeset_evidence 取会话证据 id, 再调用 changeset_record 记录变更说明, "
        f'base: "{base}", 结果只引用 changeset_evidence 返回的证据 id。'
        "随后做独立评审: 不要复用开发变更说明的结论, 自己核对 git diff、原始需求与证据, "
        f'再调用 review_record 记录, base: "{base}", 证据只引用 changeset_evidence 返回的 id。'
        "本轮不要修改项目文件。完成后简要总结, 并提示可用 /cmd changeset 查看或操作。"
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

_REVIEW_PROPERTIES: dict[str, JsonValue] = {
    "base": {
        "type": "string",
        "enum": ["worktree", "branch"],
        "description": "变更范围, 默认 worktree",
    },
    "verdict": {
        "type": "string",
        "enum": ["accept", "revise", "reject"],
        "description": "评审结论",
    },
    "reason": {"type": "string", "description": "结论理由"},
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


class ReviewRecordTool:
    name = "review_record"
    label = "记录独立评审"
    description = (
        "按当前版本与需求来源校验并保存独立评审结论与发现, 证据只引用 changeset_evidence 返回的 id."
    )
    parameters = JsonSchemaObject(properties=_REVIEW_PROPERTIES, required=("verdict",))
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = "review_record: 校验并保存独立评审的结论与发现"
    prompt_guidelines: str | None = (
        "独立评审先取证据再记录, 发现与变更说明矛盾时直接写出, 证据只引用返回的 id"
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
            f"已记录评审: {verdict if isinstance(verdict, str) else ''}, 版本 {version_key}。"
            "查看请用 /cmd review。",
            structured_content=cast("JsonValue", parsed),
        )


def _quick_action_handler(ctx: QuickActionContext) -> None:
    ctx.send_message(_GENERATE_PROMPT)


def _review_action_handler(ctx: QuickActionContext) -> None:
    ctx.send_message(_REVIEW_PROMPT)


def _fresh_record(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    return cast("dict[str, JsonValue]", record).get("stale") is not True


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
    changeset_fresh = _fresh_record(records.get("changeset"))
    review_fresh = _fresh_record(records.get("review"))
    if changeset_fresh and review_fresh:
        return
    prompt = _auto_review_prompt(base) if changeset_fresh else _auto_flow_prompt(base)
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
            return "还没有评审记录。点击「独立评审」, 或让助手核对改动后记录。"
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
    api.register_quick_action(
        QuickAction(
            id="changeset-generate",
            label="生成变更说明",
            kind="button",
            description="让助手先取会话证据, 再记录一份结构化变更说明",
            handler=_quick_action_handler,
        )
    )
    api.register_quick_action(
        QuickAction(
            id="review-run",
            label="独立评审",
            kind="button",
            description="让助手独立核对改动与需求, 记录评审结论和发现",
            handler=_review_action_handler,
        )
    )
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
