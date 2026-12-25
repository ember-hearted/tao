"""内置 Changeset 扩展: 让会话产出带证据的变更说明与独立评审.

注册提示段 changeset_method、工具 changeset_evidence、changeset_record 与
review_record, 以及命令 changes、commit、pr、mr、review 与统一入口 changeset.
手动操作走评审台「变更评审」或 /cmd changeset; 设置 changeset_auto 开启后,
主回合结束且工作区有改动时先用会话模型判断最新一条用户消息是要改代码还是只是
询问讨论, 确认要改后才派后台子代理生成变更说明与独立评审; 判断不出来时问用户.
扩展通过 api.session_entries() 读当前会话条目, 通过 api.append_record() 写入
 tao.changeset 与 tao.review 记录.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, cast

import app.changeset
from agent.ask_user import Question
from agent.extensions import (
    ExtensionAPI,
    RegisteredCommand,
    RegisteredSection,
)
from agent.loop import FinishTurnHook, TurnContext
from ai.message import JsonValue, ToolCall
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
    has_worktree_changes,
    is_fresh_record,
    judge_request,
    last_request_from,
    parse_changeset,
    parse_review,
    render_changeset,
    render_review,
    requirement_from,
)
from app.settings import changeset_auto_config

_METHOD_TEXT = """Changeset writing rules:
- Restate the user's requirement in your own words in goal: what the user wants and why, \
not a copy of their message.
- State user-visible outcomes first, then the implementation mechanism.
- Write implementation.steps as 3 to 6 macro-level milestones in plain words: no function \
names, file paths, or code snippets.
- Keep comparisons and findings short; the review board condenses them into a single score bar.
- Bind every claim to session evidence: first call changeset_evidence to get evidence ids, then \
record with changeset_record; evidence in results may cite only those ids.
- Write unknown for anything not verified; do not invent numbers.
- State costs, existing capabilities reused, and out-of-scope changes.
- Explain symptom, cause, and fix; do not write a step-by-step log.
- Use short sentences, cut filler, and avoid exclamation marks.
- Commit messages use type(scope): subject.
- PR/MR body headings in order: ## Why, ## What changed, ## Scope, ## Tradeoffs, ## Blast Radius, \
## Verification; drop empty sections.
- If one PR covers several requirements, list each under ## Why with a ### heading and mirror \
the same ### heading under ## What changed; the review board shows them as breadcrumbs.
- The commit message and PR/MR body are generated from the same recorded changeset; if the record \
is stale, regenerate it before publishing.
- Review is independent of development notes: verify git changes, requirements, and evidence \
yourself and do not reuse the development notes' conclusions; when a finding contradicts the \
changeset, state it directly in the finding, and cite only ids returned by changeset_evidence; \
record the verdict and findings with review_record.
- Manual actions use the review board's "Changeset review" or /cmd changeset."""

_MISSING_CHANGESET = "还没有记录变更说明。评审台「变更评审」可生成变更说明, 或让助手先取证据记录。"

_RECORD_PROPERTIES: dict[str, JsonValue] = {
    "title": {"type": "string", "description": "One-line title"},
    "goal": {
        "type": "string",
        "description": "The user's requirement restated in your own words: what the user wants",
    },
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
            "steps": {
                "type": "array",
                "items": {"type": "string", "description": "Macro milestone; no code or paths"},
            },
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
    "goal",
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


_AUTO_QUESTION = "刚刚这轮像是询问或讨论。要生成变更说明与独立评审吗?"
_AUTO_OPTIONS = ("生成", "不生成")
_AUTO_RECOMMENDED = "不生成"
_NEGATIVE_HINTS = ("不", "别", "无需", "不用", "no", "skip", "later")
_POSITIVE_HINTS = ("生成", "要", "是", "好", "可以", "需要", "yes", "ok")


def _wants_generation(answer: str) -> bool:
    text = answer.strip().lower()
    if text == _AUTO_OPTIONS[0]:
        return True
    if text == _AUTO_OPTIONS[1]:
        return False
    if any(hint in text for hint in _NEGATIVE_HINTS):
        return False
    return any(hint in text for hint in _POSITIVE_HINTS)


async def _ask_generate(api: ExtensionAPI) -> bool:
    """判断不出来时问用户要不要生成; 没有提问通道、跳过或答不清都按不生成处理."""
    try:
        answer = await api.ask_user(
            Question(text=_AUTO_QUESTION, options=_AUTO_OPTIONS, recommended=_AUTO_RECOMMENDED)
        )
    except Exception:
        return False
    return answer is not None and _wants_generation(answer)


def _auto_generate(api: ExtensionAPI) -> FinishTurnHook:
    """改动完成后按开关与用户意图派后台子代理生成变更说明与独立评审."""
    tried: str | None = None

    async def handler(context: TurnContext, signal: AbortHandle) -> None:
        nonlocal tried
        del signal
        if not changeset_auto_config():
            return None
        message = context.message
        if message.stop_reason != "stop" or any(
            isinstance(block, ToolCall) for block in message.content
        ):
            return None
        try:
            cwd = Path(api.cwd)
            if not await asyncio.to_thread(has_worktree_changes, cwd):
                return None
            entries = api.session_entries()
            requirement = requirement_from(entries)
            if requirement is None:
                return None
            version = await asyncio.to_thread(change_version, cwd, "worktree")
            if version.key == tried:
                return None
            records = current_records(entries, version.key, requirement.source)
            changeset_fresh = is_fresh_record(records.get("changeset"))
            if changeset_fresh and is_fresh_record(records.get("review")):
                return None
            request = last_request_from(entries)
            if request is None:
                return None
            judgement = await judge_request(api.complete, request.text)
            if judgement.intent == "discuss":
                tried = version.key
                return None
            if judgement.intent == "unclear" and not await _ask_generate(api):
                tried = version.key
                return None
            tried = version.key
            prompt = changeset_task_prompt(
                "worktree", review_only=changeset_fresh, prefix="Changes completed. "
            )
            await api.spawn_subagent(prompt)
        except Exception:
            return None
        return None

    return handler


def activate(api: ExtensionAPI) -> None:
    api.register_section(RegisteredSection(name="changeset_method", order=1250, text=_METHOD_TEXT))
    api.register_tool(EvidenceTool(api))
    api.register_tool(RecordTool(api))
    api.register_tool(ReviewRecordTool(api))
    api.on("finish_turn", _auto_generate(api))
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
