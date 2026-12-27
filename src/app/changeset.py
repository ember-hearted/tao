"""一次变更的稳定版本、需求来源, 以及 ChangeSet 与 Review 记录的读写边界。

版本把仓库根、分支、基线、基线提交、HEAD 提交与内容摘要绑在一起, key 是这六项的
规范 JSON 的 sha256 前 16 位。分支范围用分叉点到 HEAD 的补丁摘要, 工作区范围用
HEAD 到工作区的补丁加未跟踪文件摘要, 哈希直接吃进程输出字节, 不做编码归一化。

ChangeSet 与 Review 存成会话自定义条目 tao.changeset 与 tao.review。磁盘数据在
入口处严格校验, 列表与文本有长度上限; 缺口径的 pass 降级成 unknown, 指向未知证据
的引用直接丢弃。旧记录版本或需求来源与当前不符时标 stale。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from agent.compaction import user_turn
from agent.entry import CustomEntry, MessageEntry, SessionEntry
from agent.session import SessionStore
from ai.message import (
    AssistantMessage,
    JsonValue,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.process import spawn, tool_environment

from .worktrees import _git, _git_raw, branch_status

CHANGESET_KIND = "tao.changeset"
REVIEW_KIND = "tao.review"

_ACCEPTANCE = (
    "Check each explicit user requirement separately against the real user workflow, not "
    "code quality. Describe the user's action and expected versus observed result. "
    "Use try_steps for manual trial instructions (plain text only, never execute them). "
    "Compare observable behavior before and after with the same input; link comparison "
    "by exact comparisons.title when available. Mark unverified results unknown and say "
    "what remains untested. File writes do not prove runtime behavior."
)

METHOD_TEXT = f"""Changeset writing rules:
- Restate the user's requirement in your own words in goal: what the user wants and why, \
not a copy of their message.
- State user-visible outcomes first, then the implementation mechanism.
- Write implementation.steps as 3 to 6 macro-level milestones in plain words: no function \
names, file paths, or code snippets.
- Write one outcome per explicit requirement. {_ACCEPTANCE}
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

_MAX_TEXT = 500
_MAX_NOTE = 2000
_MAX_LONG = 4000
_MAX_STEPS = 20
_MAX_FINDINGS = 30
_MAX_OUTCOMES = 100
_MAX_COMPARISONS = 50
_MAX_COSTS = 50
_MAX_REUSE = 100
_MAX_IMPACT = 1000
_MAX_FILES = 1000
_MAX_EVIDENCE = 200
_MAX_REFS = 100

_VERSION_FIELDS = ("repo", "branch", "base", "base_commit", "head", "digest", "key")
_OUTCOME_STATUS = ("pass", "fail", "unknown")
_EVIDENCE_OUTCOMES = ("passed", "failed", "unknown")
_SCOPES = ("related", "extra", "unknown")
_VERDICTS = ("accept", "revise", "reject")
_SEVERITIES = ("high", "medium", "low")
_DIFF_OPTIONS = (
    "-c",
    "core.fsmonitor=false",
    "--no-optional-locks",
)
_HARDENING = (
    "--no-renames",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--ignore-submodules=dirty",
    "--relative",
)
_HASH_CHUNK = 1 << 20
_COMMAND_PATTERN = re.compile(
    r"\b(pytest|unittest|vitest|jest|test|check|ruff|pyright|web-test|build)\b"
)
_MAX_EVIDENCE_ROWS = 40
_MAX_DETAIL_LINE = 300
_COMMIT_TYPES = (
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
)
_MAX_SCOPE = 40
_MAX_SUBJECT = 500
_CLI_TIMEOUT = 20
_URL_PATTERN = re.compile(r"https?://\S+")
_PR_CREATE = re.compile(
    r"(?:^|&&|[;\n])\s*gh(?:\.exe)?\s+(?:(?:-R|--repo)\s+\S+\s+)?pr\s+create(?:\s|$)"
)
_PR_URL = re.compile(r"https://github\.com/[\w-]+/[\w.-]+/pull/[1-9][0-9]*", re.ASCII)


class ChangesetError(ValueError):
    """变更记录不符合约定形状或超出边界。"""


def _canonical_json(fields: dict[str, str]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


@dataclass(frozen=True, slots=True)
class ChangeVersion:
    """一次改动的稳定版本。key 由六个字段的规范 JSON 取 sha256 前 16 位。"""

    repo: str
    branch: str
    base: str
    base_commit: str
    head: str
    digest: str

    @property
    def key(self) -> str:
        fields = {
            "repo": self.repo,
            "branch": self.branch,
            "base": self.base,
            "base_commit": self.base_commit,
            "head": self.head,
            "digest": self.digest,
        }
        return hashlib.sha256(_canonical_json(fields)).hexdigest()[:16]

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "repo": self.repo,
            "branch": self.branch,
            "base": self.base,
            "base_commit": self.base_commit,
            "head": self.head,
            "digest": self.digest,
            "key": self.key,
        }


def fork_point(cwd: Path, head: str) -> tuple[str, str]:
    """找主分支分叉点, 返回 (分叉引用名, 共同祖先提交)。"""
    candidates = ["refs/heads/main", "refs/heads/master", "refs/remotes/origin/main"]
    with suppress(OSError):
        candidates.insert(0, _git(cwd, "symbolic-ref", "refs/remotes/origin/HEAD"))
    for ref in candidates:
        try:
            return ref.removeprefix("refs/heads/"), _git(cwd, "merge-base", head, ref)
        except OSError:
            continue
    raise OSError("无法找到与主分支的共同祖先")


def _digest(patch: bytes) -> str:
    return hashlib.sha256(patch).hexdigest()


def change_version(cwd: Path, base: str) -> ChangeVersion:
    """按工作区或分支范围算出当前版本; Git 事实读不到时抛 OSError。"""
    if base not in ("worktree", "branch"):
        raise ValueError(f"无效的变更范围: {base}")
    cwd = Path(cwd)
    branch, committed = branch_status(cwd)
    if branch is None:
        raise OSError("未找到可用的 Git 工作区")
    try:
        repo = str(Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve())
    except ValueError as error:
        raise OSError("未找到可用的 Git 工作区") from error
    try:
        if base == "branch":
            if not committed:
                raise OSError("当前分支还没有提交")
            head = _git(cwd, "rev-parse", "--verify", "HEAD")
            name, base_commit = fork_point(cwd, head)
            patch = _git_raw(
                cwd,
                *_DIFF_OPTIONS,
                "diff",
                *_HARDENING,
                base_commit,
                head,
                "--",
                ".",
                timeout=15,
            )
            return ChangeVersion(
                repo=repo,
                branch=branch,
                base=name,
                base_commit=base_commit,
                head=head,
                digest=_digest(patch),
            )
        head = _git(cwd, "rev-parse", "--verify", "HEAD") if committed else ""
        revisions = (head,) if head else ("--cached",)
        patch = _git_raw(
            cwd,
            *_DIFF_OPTIONS,
            "diff",
            *_HARDENING,
            *revisions,
            "--",
            ".",
            timeout=15,
        )
        hasher = hashlib.sha256(patch)
        names = _git_raw(
            cwd,
            *_DIFF_OPTIONS,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            ".",
        )
        for name in names.split(b"\0"):
            if not name:
                continue
            hasher.update(b"\0")
            hasher.update(name)
            hasher.update(b"\0")
            with (cwd / os.fsdecode(name)).open("rb") as handle:
                for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
                    hasher.update(chunk)
        return ChangeVersion(
            repo=repo,
            branch=branch,
            base="HEAD",
            base_commit=head,
            head=head,
            digest=hasher.hexdigest(),
        )
    except ValueError as error:
        raise OSError("无法读取 Git 事实") from error


@dataclass(frozen=True, slots=True)
class Requirement:
    """本次改动的需求原文与它来自哪条会话条目。"""

    text: str
    source: str
    at: str

    def to_dict(self) -> dict[str, JsonValue]:
        return {"text": self.text, "source": self.source, "at": self.at}


def _message_text(message: UserMessage) -> str:
    if isinstance(message.content, str):
        return message.source_text or message.content
    joined = " ".join(block.text for block in message.content if isinstance(block, TextContent))
    return message.source_text or joined


def requirement_from(entries: Sequence[SessionEntry]) -> Requirement | None:
    """首条真实用户消息始终是记录的需求锚点。"""
    return next(requirement_turns(entries), None)


def requirement_turns(entries: Iterable[SessionEntry]) -> Iterator[Requirement]:
    """按顺序读取需求及补充, 跳过注入、设置提示与子代理回报。"""
    for entry in entries:
        if not isinstance(entry, MessageEntry):
            continue
        message = entry.message
        if not isinstance(message, UserMessage) or not user_turn(message):
            continue
        text = _message_text(message)
        if not text.strip():
            continue
        yield Requirement(text=text, source=entry.id, at=entry.at)


def _tool_text(message: ToolResultMessage) -> str:
    return "\n".join(block.text for block in message.content if isinstance(block, TextContent))


def collect_evidence(entries: Sequence[SessionEntry]) -> list[dict[str, JsonValue]]:
    """把会话里的测试命令与文件写入折成证据行, 保留最新的 40 条。"""
    calls: dict[str, tuple[str, dict[str, JsonValue]]] = {}
    rows: list[dict[str, JsonValue]] = []
    for entry in entries:
        if not isinstance(entry, MessageEntry):
            continue
        message = entry.message
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolCall):
                    calls[block.id] = (block.name, block.arguments)
            continue
        if not isinstance(message, ToolResultMessage):
            continue
        known = calls.get(message.tool_call_id)
        if known is None:
            continue
        name, arguments = known
        outcome = "failed" if message.is_error else "passed"
        if name == "bash":
            command = arguments.get("command")
            if not isinstance(command, str) or _COMMAND_PATTERN.search(command) is None:
                continue
            rows.append(
                {
                    "id": message.tool_call_id,
                    "kind": "command",
                    "label": command.strip()[:300],
                    "outcome": outcome,
                    "detail": _tool_text(message)[-2000:],
                }
            )
        elif name in ("edit", "write"):
            path = arguments.get("path")
            if not isinstance(path, str) or not path.strip():
                continue
            rows.append(
                {
                    "id": message.tool_call_id,
                    "kind": "file",
                    "label": path.strip(),
                    "outcome": outcome,
                    "detail": "",
                }
            )
    return rows[-_MAX_EVIDENCE_ROWS:]


def _record_text(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def _record_rows(value: JsonValue) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list):
        return []
    return [cast("dict[str, JsonValue]", row) for row in value if isinstance(row, dict)]


def _record_strings(value: JsonValue) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _inline(text: str, limit: int = _MAX_DETAIL_LINE) -> str:
    return " ".join(text.split())[:limit]


def render_changeset(
    record: dict[str, JsonValue], requirement: Requirement | None, *, stale: bool
) -> str:
    """把一份已校验的 ChangeSet 渲染成命令输出用的纯文本。"""
    blocks: list[str] = []
    version = record.get("version")
    key = version.get("key") if isinstance(version, dict) else ""
    header = [f"版本: {_record_text(key)}"]
    if stale:
        header.append("状态: 已过期, 当前改动或需求已变化, 请重新生成变更说明。")
    blocks.append("\n".join(header))

    requirement_lines = [requirement.text] if requirement is not None else ["未记录"]
    goal = _record_text(record.get("goal"))
    if goal:
        requirement_lines.append(f"复述: {goal}")
    blocks.append("需求\n" + "\n".join(requirement_lines))

    outcomes = _record_rows(record.get("outcomes"))
    if outcomes:
        lines: list[str] = []
        for row in outcomes:
            refs = ", ".join(_record_strings(row.get("evidence"))) or "无"
            lines.append(
                "- [{status}] {name}: 期望 {expected}; 实际 {actual}; 证据 {refs}".format(
                    status=_record_text(row.get("status")),
                    name=_record_text(row.get("name")),
                    expected=_record_text(row.get("expected")),
                    actual=_record_text(row.get("actual")),
                    refs=refs,
                )
            )
            for index, step in enumerate(_record_strings(row.get("try_steps")), 1):
                lines.append(f"  试用 {index}. {step}")
            if comparison := _record_text(row.get("comparison")):
                lines.append(f"  对比: {comparison}")
        blocks.append("结果\n" + "\n".join(lines))
    else:
        blocks.append("结果\n未记录")

    implementation = record.get("implementation")
    impl = implementation if isinstance(implementation, dict) else {}
    summary = _record_text(impl.get("summary"))
    steps = _record_strings(impl.get("steps"))
    if summary or steps:
        lines = [summary] if summary else []
        lines.extend(f"- {step}" for step in steps)
        blocks.append("实现\n" + "\n".join(lines))
    else:
        blocks.append("实现\n未记录")

    comparisons = _record_rows(record.get("comparisons"))
    if comparisons:
        lines = []
        for row in comparisons:
            before = "; ".join(_record_strings(row.get("before"))) or "无"
            after = "; ".join(_record_strings(row.get("after"))) or "无"
            note = _record_text(row.get("note"))
            tail = f" 备注: {note}" if note else ""
            lines.append(f"- {_record_text(row.get('title'))}: 前 {before} -> 后 {after}{tail}")
        blocks.append("前后对照\n" + "\n".join(lines))
    else:
        blocks.append("前后对照\n未记录")

    costs = _record_rows(record.get("costs"))
    if costs:
        lines = []
        for row in costs:
            note = _record_text(row.get("note"))
            tail = f" 备注: {note}" if note else ""
            label = _record_text(row.get("label"))
            baseline = _record_text(row.get("baseline"))
            current = _record_text(row.get("current"))
            lines.append(f"- {label}: 基线 {baseline} -> 当前 {current}{tail}")
        blocks.append("代价\n" + "\n".join(lines))
    else:
        blocks.append("代价\n未记录")

    reuse = _record_rows(record.get("reuse"))
    if reuse:
        lines = []
        for row in reuse:
            flag = "复用" if row.get("reused") is True else "未复用"
            note = _record_text(row.get("note"))
            tail = f" 备注: {note}" if note else ""
            lines.append(f"- {flag} {_record_text(row.get('name'))}{tail}")
        blocks.append("复用\n" + "\n".join(lines))
    else:
        blocks.append("复用\n未记录")

    impact = _record_rows(record.get("impact"))
    if impact:
        lines = []
        for row in impact:
            paths = ", ".join(_record_strings(row.get("paths"))) or "无"
            note = _record_text(row.get("note"))
            tail = f" 备注: {note}" if note else ""
            lines.append(
                f"- {_record_text(row.get('name'))} [{_record_text(row.get('scope'))}] "
                f"{paths}{tail}"
            )
        blocks.append("影响\n" + "\n".join(lines))
    else:
        blocks.append("影响\n未记录")

    evidence = _record_rows(record.get("evidence"))
    if evidence:
        lines = []
        for row in evidence:
            detail = _inline(_record_text(row.get("detail")))
            base = (
                f"- {_record_text(row.get('id'))} "
                f"[{_record_text(row.get('outcome'))}] "
                f"{_record_text(row.get('kind'))}: {_record_text(row.get('label'))}"
            )
            lines.append(f"{base} | {detail}" if detail else base)
        blocks.append("证据\n" + "\n".join(lines))
    else:
        blocks.append("证据\n未记录")

    return "\n\n".join(blocks)


def _commit_fields(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
    value = record.get("commit")
    title = _record_text(record.get("title"))
    if not isinstance(value, dict):
        return {"type": "", "scope": "", "subject": title}
    subject = _record_text(value.get("subject")) or title
    return {
        "type": _record_text(value.get("type")),
        "scope": _record_text(value.get("scope")),
        "subject": subject,
    }


def commit_subject(record: dict[str, JsonValue]) -> str:
    """提交信息首行: type(scope): subject、type: subject 或纯 subject。"""
    fields = _commit_fields(record)
    kind = cast("str", fields["type"])
    scope = cast("str", fields["scope"])
    subject = cast("str", fields["subject"])
    if not kind:
        return subject
    if scope:
        return f"{kind}({scope}): {subject}"
    return f"{kind}: {subject}"


def _changed_lines(record: dict[str, JsonValue]) -> list[str]:
    lines: list[str] = []
    for row in _record_rows(record.get("outcomes")):
        name = _record_text(row.get("name"))
        actual = _record_text(row.get("actual"))
        if name and actual:
            lines.append(f"- {name}: {actual}")
        elif name or actual:
            lines.append(f"- {name or actual}")
    implementation = record.get("implementation")
    impl = implementation if isinstance(implementation, dict) else {}
    lines.extend(f"- {step}" for step in _record_strings(impl.get("steps")))
    return lines


def render_commit(record: dict[str, JsonValue], requirement: Requirement | None) -> str:
    """从一条记录生成提交信息: 首行标题, 空行后跟需求、改动与验证。"""
    parts: list[str] = []
    if requirement is not None and requirement.text.strip():
        parts.append(f"需求: {_inline(requirement.text)}")
    changed = _changed_lines(record)
    if changed:
        parts.append("改动:\n" + "\n".join(changed))
    verification: list[str] = []
    for row in _record_rows(record.get("evidence")):
        verification.append(
            f"- {_record_text(row.get('kind'))}/{_record_text(row.get('outcome'))}: "
            f"{_record_text(row.get('label'))}"
        )
    if verification:
        parts.append("验证:\n" + "\n".join(verification))
    subject = commit_subject(record)
    if not parts:
        return subject
    return subject + "\n\n" + "\n\n".join(parts)


def render_pr_body(record: dict[str, JsonValue], requirement: Requirement | None) -> str:
    """从一条记录生成 PR/MR 正文, 按固定标题顺序, 空段删掉。"""
    sections: list[str] = []

    why: list[str] = []
    if requirement is not None and requirement.text.strip():
        why.append(requirement.text.strip())
    implementation = record.get("implementation")
    impl = implementation if isinstance(implementation, dict) else {}
    summary = _record_text(impl.get("summary"))
    if summary:
        why.append(summary)
    if why:
        sections.append("## Why\n" + "\n\n".join(why))

    changed = _changed_lines(record)
    if changed:
        sections.append("## What changed\n" + "\n".join(changed))

    scope: list[str] = []
    blast: list[str] = []
    for row in _record_rows(record.get("impact")):
        name = _record_text(row.get("name"))
        paths = ", ".join(_record_strings(row.get("paths"))) or "无"
        note = _record_text(row.get("note"))
        tail = f" ({note})" if note else ""
        kind = _record_text(row.get("scope"))
        if kind == "related":
            scope.append(f"- {name}: {paths}{tail}")
        elif kind in ("extra", "unknown"):
            blast.append(f"- [{kind}] {name}: {paths}{tail}")
    if scope:
        sections.append("## Scope\n" + "\n".join(scope))

    tradeoffs: list[str] = []
    for row in _record_rows(record.get("costs")):
        line = (
            f"- {_record_text(row.get('label'))}: "
            f"{_record_text(row.get('baseline'))} -> {_record_text(row.get('current'))}"
        )
        note = _record_text(row.get("note"))
        tradeoffs.append(f"{line} ({note})" if note else line)
    for row in _record_rows(record.get("comparisons")):
        title = _record_text(row.get("title"))
        before = "; ".join(_record_strings(row.get("before"))) or "无"
        after = "; ".join(_record_strings(row.get("after"))) or "无"
        line = f"- {title}: {before} -> {after}"
        note = _record_text(row.get("note"))
        tradeoffs.append(f"{line}; 备注: {note}" if note else line)
    for row in _record_rows(record.get("reuse")):
        flag = "复用" if row.get("reused") is True else "未复用"
        line = f"- {flag} {_record_text(row.get('name'))}"
        note = _record_text(row.get("note"))
        tradeoffs.append(f"{line} ({note})" if note else line)
    if tradeoffs:
        sections.append("## Tradeoffs\n" + "\n".join(tradeoffs))

    if blast:
        sections.append("## Blast Radius\n" + "\n".join(blast))

    verification: list[str] = []
    for row in _record_rows(record.get("outcomes")):
        name = _record_text(row.get("name"))
        actual = _record_text(row.get("actual"))
        status = _record_text(row.get("status"))
        if name or actual:
            verification.append(f"- [{status}] {name}: {actual}")
        elif status:
            verification.append(f"- [{status}]")
    for row in _record_rows(record.get("evidence")):
        verification.append(
            f"- [{_record_text(row.get('outcome'))}] {_record_text(row.get('kind'))}: "
            f"{_record_text(row.get('label'))}"
        )
    if verification:
        sections.append("## Verification\n" + "\n".join(verification))

    return "\n\n".join(sections)


_VERDICT_NAMES = {"accept": "接受", "revise": "要求修改", "reject": "拒绝"}
_SEVERITY_NAMES = {"high": "高", "medium": "中", "low": "低"}


def render_review(
    record: dict[str, JsonValue], requirement: Requirement | None, *, stale: bool
) -> str:
    """把一份已校验的 Review 渲染成命令输出用的纯文本。"""
    version = record.get("version")
    key = _record_text(version.get("key") if isinstance(version, dict) else "")
    header = [f"版本: {key}"]
    if stale:
        header.append("状态: 已过期, 当前改动或需求已变化, 请重新评审。")
    header.append("评审独立于开发变更说明, 冲突时以评审为准。")
    blocks = ["\n".join(header)]

    verdict = _record_text(record.get("verdict"))
    blocks.append("结论\n" + _VERDICT_NAMES.get(verdict, "未定"))
    reason = _record_text(record.get("reason"))
    blocks.append("理由\n" + (reason or "未记录"))

    findings = _record_rows(record.get("findings"))
    if findings:
        lines: list[str] = []
        for row in findings:
            severity = _record_text(row.get("severity"))
            head = f"- [{_SEVERITY_NAMES.get(severity, '未分级')}] {_record_text(row.get('title'))}"
            detail = _inline(_record_text(row.get("detail")))
            refs = ", ".join(_record_strings(row.get("evidence"))) or "无"
            parts = [head]
            if detail:
                parts.append(detail)
            parts.append(f"证据 {refs}")
            lines.append(" | ".join(parts))
        blocks.append("发现\n" + "\n".join(lines))
    else:
        blocks.append("发现\n未记录")

    requirement_lines = [requirement.text] if requirement is not None else ["未记录"]
    blocks.append("需求\n" + "\n".join(requirement_lines))
    return "\n\n".join(blocks)


def _run_cli(argv: Sequence[str], cwd: Path, *, missing: str) -> tuple[int, str, str]:
    try:
        with spawn(list(argv), cwd=str(cwd), env=tool_environment()) as process:
            try:
                out, err = process.communicate(timeout=_CLI_TIMEOUT)
            except subprocess.TimeoutExpired as error:
                process.kill()
                process.communicate()
                raise OSError(f"{argv[0]} 命令超时") from error
            return (
                process.returncode,
                out.decode(errors="replace"),
                err.decode(errors="replace"),
            )
    except FileNotFoundError as error:
        raise OSError(missing) from error


def _last_url(text: str) -> str:
    found = _URL_PATTERN.findall(text)
    if not found:
        return ""
    return found[-1].rstrip(".,;:)]}>\"'")


def is_pr_create_command(command: object) -> bool:
    """命令是否可能创建 GitHub PR; 排除 --dry-run 与 || 串联."""
    return (
        isinstance(command, str)
        and _PR_CREATE.search(command) is not None
        and "--dry-run" not in command
        and "||" not in command
    )


def pr_url_from_output(output: str) -> str | None:
    """输出里最后一个整行匹配 GitHub PR 地址的行."""
    latest: str | None = None
    for line in output.splitlines():
        url = line.strip()
        if _PR_URL.fullmatch(url):
            latest = url
    return latest


def publish_pr(cwd: Path, title: str, body: str) -> str:
    """用本机 gh 创建或更新当前分支的 PR, 返回结果文案。"""
    cwd = Path(cwd)
    missing = "未找到 gh 命令, 请先安装 GitHub CLI"
    code, out, _ = _run_cli(["gh", "pr", "view", "--json", "url"], cwd, missing=missing)
    if code == 0:
        try:
            raw: JsonValue = json.loads(out)
        except ValueError as error:
            raise OSError("无法解析 PR 地址") from error
        url = _record_text(raw.get("url")) if isinstance(raw, dict) else ""
        if not url:
            raise OSError("无法解析 PR 地址")
        code, _, err = _run_cli(
            ["gh", "pr", "edit", "--title", title, "--body", body], cwd, missing=missing
        )
        if code:
            raise OSError(err.strip()[-500:] or "更新 PR 失败")
        return f"已更新 PR {url}"
    code, out, err = _run_cli(
        ["gh", "pr", "create", "--title", title, "--body", body], cwd, missing=missing
    )
    if code:
        raise OSError(err.strip()[-500:] or "创建 PR 失败")
    url = _last_url(out)
    if not url:
        raise OSError("未读到 PR 地址")
    return f"已创建 PR {url}"


def publish_mr(cwd: Path, title: str, body: str) -> str:
    """用本机 glab 创建或更新当前分支的 MR, 返回结果文案。"""
    cwd = Path(cwd)
    missing = "未找到 glab 命令, 请先安装 GitLab CLI"
    code, out, _ = _run_cli(["glab", "mr", "view", "--output", "json"], cwd, missing=missing)
    if code == 0:
        try:
            raw: JsonValue = json.loads(out)
        except ValueError as error:
            raise OSError("无法解析 MR 地址") from error
        url = _record_text(raw.get("web_url")) if isinstance(raw, dict) else ""
        if not url:
            raise OSError("无法解析 MR 地址")
        code, _, err = _run_cli(
            ["glab", "mr", "update", "--title", title, "--description", body],
            cwd,
            missing=missing,
        )
        if code:
            raise OSError(err.strip()[-500:] or "更新 MR 失败")
        return f"已更新 MR {url}"
    code, out, err = _run_cli(
        ["glab", "mr", "create", "--title", title, "--description", body],
        cwd,
        missing=missing,
    )
    if code:
        raise OSError(err.strip()[-500:] or "创建 MR 失败")
    url = _last_url(out)
    if not url:
        raise OSError("未读到 MR 地址")
    return f"已创建 MR {url}"


def _as_object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ChangesetError(f"{what} 应为对象")
    return cast("dict[str, JsonValue]", value)


def _text(data: dict[str, JsonValue], key: str, limit: int = _MAX_TEXT) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ChangesetError(f"字段 {key} 应为字符串")
    text = value.strip()
    if len(text) > limit:
        raise ChangesetError(f"字段 {key} 不能超过 {limit} 字符")
    return text


def _required_text(data: dict[str, JsonValue], key: str, limit: int = _MAX_TEXT) -> str:
    text = _text(data, key, limit)
    if not text:
        raise ChangesetError(f"缺字段 {key}")
    return text


def _rows(value: JsonValue, what: str, limit: int) -> list[dict[str, JsonValue]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ChangesetError(f"字段 {what} 应为数组")
    if len(value) > limit:
        raise ChangesetError(f"字段 {what} 不能超过 {limit} 项")
    rows: list[dict[str, JsonValue]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ChangesetError(f"{what} 每项应为对象")
        rows.append(cast("dict[str, JsonValue]", item))
    return rows


def _strings(
    data: dict[str, JsonValue],
    key: str,
    limit: int = _MAX_STEPS,
    max_len: int = _MAX_TEXT,
) -> list[str]:
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ChangesetError(f"字段 {key} 应为字符串数组")
    if len(value) > limit:
        raise ChangesetError(f"字段 {key} 不能超过 {limit} 项")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ChangesetError(f"字段 {key} 应为字符串数组")
        text = item.strip()
        if len(text) > max_len:
            raise ChangesetError(f"字段 {key} 的每项不能超过 {max_len} 字符")
        if text:
            out.append(text)
    return out


def _choice(
    data: dict[str, JsonValue],
    key: str,
    options: tuple[str, ...],
    default: str | None,
) -> str:
    value = data.get(key)
    if value is None:
        if default is not None:
            return default
        raise ChangesetError(f"缺字段 {key}")
    if not isinstance(value, str) or value not in options:
        raise ChangesetError(f"字段 {key} 应为 {'/'.join(options)}")
    return value


def _flag(data: dict[str, JsonValue], key: str) -> bool:
    value = data.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ChangesetError(f"字段 {key} 应为布尔值")
    return value


def _commit(value: JsonValue, title: str) -> dict[str, JsonValue]:
    if value is None:
        return {"type": "", "scope": "", "subject": title}
    data = _as_object(value, "字段 commit")
    kind = _text(data, "type")
    if kind not in _COMMIT_TYPES:
        options = "/".join(item for item in _COMMIT_TYPES if item)
        raise ChangesetError(f"字段 commit.type 应为 {options} 或留空")
    scope = _text(data, "scope", _MAX_SCOPE)
    subject = _text(data, "subject", _MAX_SUBJECT) or title
    return {"type": kind, "scope": scope, "subject": subject}


def _version(value: JsonValue) -> dict[str, JsonValue]:
    data = _as_object(value, "字段 version")
    parsed: dict[str, JsonValue] = {}
    for name in _VERSION_FIELDS:
        item = data.get(name)
        if not isinstance(item, str):
            raise ChangesetError(f"version.{name} 应为字符串")
        if len(item) > _MAX_LONG:
            raise ChangesetError(f"version.{name} 不能超过 {_MAX_LONG} 字符")
        parsed[name] = item
    version = ChangeVersion(
        repo=cast("str", parsed["repo"]),
        branch=cast("str", parsed["branch"]),
        base=cast("str", parsed["base"]),
        base_commit=cast("str", parsed["base_commit"]),
        head=cast("str", parsed["head"]),
        digest=cast("str", parsed["digest"]),
    )
    if parsed["key"] != version.key:
        raise ChangesetError("version.key 与字段不符")
    return parsed


def _evidence(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "id": _required_text(row, "id"),
        "kind": _text(row, "kind"),
        "label": _text(row, "label"),
        "outcome": _choice(row, "outcome", _EVIDENCE_OUTCOMES, "unknown"),
        "detail": _text(row, "detail", _MAX_LONG),
    }


def _evidence_ids(row: dict[str, JsonValue], known: set[str]) -> list[JsonValue]:
    refs: list[JsonValue] = []
    seen: set[str] = set()
    for ident in _strings(row, "evidence", _MAX_REFS):
        if ident in known and ident not in seen:
            seen.add(ident)
            refs.append(ident)
    return refs


def _outcome(row: dict[str, JsonValue], known: set[str]) -> dict[str, JsonValue]:
    name = _text(row, "name")
    expected = _text(row, "expected")
    actual = _text(row, "actual")
    status = _choice(row, "status", _OUTCOME_STATUS, "unknown")
    refs = _evidence_ids(row, known)
    if status == "pass" and (not actual or not refs):
        status = "unknown"
    result: dict[str, JsonValue] = {
        "name": name,
        "expected": expected,
        "actual": actual,
        "status": status,
        "evidence": refs,
    }
    if steps := _strings(row, "try_steps"):
        result["try_steps"] = cast("list[JsonValue]", steps)
    if comparison := _text(row, "comparison"):
        result["comparison"] = comparison
    return result


def _implementation(value: JsonValue) -> dict[str, JsonValue]:
    if value is None:
        return {"summary": "", "steps": []}
    data = _as_object(value, "字段 implementation")
    return {
        "summary": _text(data, "summary", _MAX_LONG),
        "steps": cast("list[JsonValue]", _strings(data, "steps", _MAX_STEPS)),
    }


def _comparison(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "title": _text(row, "title"),
        "before": cast("list[JsonValue]", _strings(row, "before", _MAX_STEPS)),
        "after": cast("list[JsonValue]", _strings(row, "after", _MAX_STEPS)),
        "note": _text(row, "note", _MAX_NOTE),
    }


def _cost(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "label": _text(row, "label"),
        "baseline": _text(row, "baseline"),
        "current": _text(row, "current"),
        "note": _text(row, "note", _MAX_NOTE),
    }


def _reuse(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "name": _text(row, "name"),
        "reused": _flag(row, "reused"),
        "note": _text(row, "note", _MAX_NOTE),
    }


def _impact(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    paths = _strings(row, "paths", _MAX_FILES)
    return {
        "name": _text(row, "name"),
        "paths": cast("list[JsonValue]", paths),
        "scope": _choice(row, "scope", _SCOPES, "unknown"),
        "note": _text(row, "note", _MAX_NOTE),
    }


def parse_changeset(data: JsonValue) -> dict[str, JsonValue]:
    """严格校验一份 ChangeSet 数据, 返回规范形状; 非法时抛 ChangesetError。"""
    raw = _as_object(data, "ChangeSet")
    version = _version(raw.get("version"))
    requirement_source = _required_text(raw, "requirement_source")
    title = _required_text(raw, "title")
    goal = _text(raw, "goal", _MAX_LONG)
    evidence = [_evidence(row) for row in _rows(raw.get("evidence"), "evidence", _MAX_EVIDENCE)]
    known: set[str] = set()
    for row in evidence:
        ident = cast(str, row["id"])
        if ident in known:
            raise ChangesetError(f"evidence id 重复: {ident}")
        known.add(ident)
    comparisons = [
        _comparison(row) for row in _rows(raw.get("comparisons"), "comparisons", _MAX_COMPARISONS)
    ]
    titles = [row["title"] for row in comparisons]
    outcomes = [
        _outcome(row, known) for row in _rows(raw.get("outcomes"), "outcomes", _MAX_OUTCOMES)
    ]
    for outcome in outcomes:
        if "comparison" in outcome and titles.count(outcome["comparison"]) != 1:
            raise ChangesetError("字段 comparison 必须对应唯一的 comparisons.title")
    language = raw.get("review_language")
    return {
        **({"review_language": language} if language in ("zh", "en") else {}),
        "version": version,
        "requirement_source": requirement_source,
        "title": title,
        "goal": goal,
        "commit": _commit(raw.get("commit"), title),
        "outcomes": cast("list[JsonValue]", outcomes),
        "implementation": _implementation(raw.get("implementation")),
        "comparisons": cast("list[JsonValue]", comparisons),
        "costs": cast(
            "list[JsonValue]",
            [_cost(row) for row in _rows(raw.get("costs"), "costs", _MAX_COSTS)],
        ),
        "reuse": cast(
            "list[JsonValue]",
            [_reuse(row) for row in _rows(raw.get("reuse"), "reuse", _MAX_REUSE)],
        ),
        "impact": cast(
            "list[JsonValue]",
            [_impact(row) for row in _rows(raw.get("impact"), "impact", _MAX_IMPACT)],
        ),
        "evidence": cast("list[JsonValue]", evidence),
    }


def parse_review(data: JsonValue) -> dict[str, JsonValue]:
    """严格校验一份 Review 数据, 返回规范形状; 非法时抛 ChangesetError。"""
    raw = _as_object(data, "Review")
    version = _version(raw.get("version"))
    requirement_source = _required_text(raw, "requirement_source")
    verdict = _choice(raw, "verdict", _VERDICTS, None)
    reason = _text(raw, "reason", _MAX_NOTE)
    findings: list[JsonValue] = []
    for row in _rows(raw.get("findings"), "findings", _MAX_FINDINGS):
        findings.append(
            {
                "severity": _choice(row, "severity", _SEVERITIES, None),
                "title": _text(row, "title"),
                "detail": _text(row, "detail", _MAX_LONG),
                "evidence": cast("list[JsonValue]", _strings(row, "evidence", _MAX_REFS)),
            }
        )
    return {
        "version": version,
        "requirement_source": requirement_source,
        "verdict": verdict,
        "reason": reason,
        "findings": findings,
    }


def record_changeset(store: SessionStore, data: JsonValue) -> dict[str, JsonValue]:
    """校验后把 ChangeSet 记进会话条目 tao.changeset。"""
    record = parse_changeset(data)
    store.append_custom(CHANGESET_KIND, record)
    return record


def record_review(store: SessionStore, data: JsonValue) -> dict[str, JsonValue]:
    """校验后把 Review 记进会话条目 tao.review。"""
    record = parse_review(data)
    store.append_custom(REVIEW_KIND, record)
    return record


def _latest(
    entries: Sequence[SessionEntry],
    kind: str,
    parse: Callable[[JsonValue], dict[str, JsonValue]],
) -> dict[str, JsonValue] | None:
    for entry in reversed(entries):
        if not isinstance(entry, CustomEntry) or entry.custom_kind != kind:
            continue
        try:
            return parse(entry.data)
        except ChangesetError:
            continue
    return None


def latest_changeset(entries: Sequence[SessionEntry]) -> dict[str, JsonValue] | None:
    """最新一条可解析的 ChangeSet; 损坏的旧记录跳过。"""
    return _latest(entries, CHANGESET_KIND, parse_changeset)


def latest_review(entries: Sequence[SessionEntry]) -> dict[str, JsonValue] | None:
    """最新一条可解析的 Review; 损坏的旧记录跳过。"""
    return _latest(entries, REVIEW_KIND, parse_review)


def latest_review_verdict(entries: Sequence[SessionEntry]) -> str | None:
    """最新一条可解析 Review 的结论; 没有记录时返回 None。"""
    record = latest_review(entries)
    if record is None:
        return None
    verdict = record.get("verdict")
    return verdict if isinstance(verdict, str) else None


def _with_stale(
    record: dict[str, JsonValue] | None,
    version_key: str,
    requirement_source: str,
) -> dict[str, JsonValue] | None:
    if record is None:
        return None
    version = record.get("version")
    stored_key = version.get("key") if isinstance(version, dict) else None
    stale = stored_key != version_key or record.get("requirement_source") != requirement_source
    return {**record, "stale": stale}


def current_records(
    entries: Sequence[SessionEntry],
    version_key: str,
    requirement_source: str,
) -> dict[str, JsonValue]:
    """最新的 ChangeSet 与 Review, 各自带 stale 标记; 缺失为 None。"""
    return {
        "changeset": _with_stale(latest_changeset(entries), version_key, requirement_source),
        "review": _with_stale(latest_review(entries), version_key, requirement_source),
    }


def is_fresh_record(record: JsonValue) -> bool:
    """记录存在且没有被标成过期。"""
    return isinstance(record, dict) and record.get("stale") is not True


def has_worktree_changes(cwd: Path) -> bool:
    """工作区相对 HEAD 是否有已跟踪改动或未跟踪文件."""
    try:
        status = _git(
            cwd,
            "-c",
            "core.fsmonitor=false",
            "--no-optional-locks",
            "status",
            "--porcelain",
            "--",
            ".",
        )
    except (OSError, ValueError):
        return False
    return bool(status.strip())


def changeset_pr_prompt(
    base: str, record: dict[str, JsonValue], requirement: Requirement | None
) -> str:
    """评审台「通过评审并提 PR」发给会话的任务提示; 使用已记录的标题和正文."""
    title = commit_subject(record)
    body = render_pr_body(record, requirement)
    return (
        f"The user approved the reviewed changeset for scope base={base}. "
        "Publish this approved change as a pull request. "
        "Check git status and the current branch first. Keep the approved scope unchanged, "
        "commit the current changes if needed, push the branch, and create or update the "
        "GitHub pull request with the title and body below. Do not modify unrelated files, "
        "and do not run another independent review. Return the PR URL when finished.\n\n"
        f"Title: {title}\n\nPR body:\n{body}"
    )


def changeset_task_prompt(base: str, *, review_only: bool, prefix: str = "") -> str:
    """评审台「变更评审」发给会话的任务提示; 已有新鲜变更说明时只做独立评审。"""
    if review_only:
        return (
            f"{prefix}Independently review the current changes for scope base={base}. "
            f"{_ACCEPTANCE} Check for missing outcomes and unsupported passes. "
            "Do not trust the conclusions of the recorded development changeset; verify "
            "the git changes, original requirement, and session evidence yourself. "
            "First call changeset_evidence to get evidence ids, then record the verdict "
            "and findings with review_record, "
            f'base: "{base}", citing only ids returned by changeset_evidence. '
            "If the development notes contradict the facts, point it out directly in a "
            "finding; state clearly what was not verified, and do not invent evidence or "
            "numbers. Do not modify project files in this turn. When done, summarize "
            "briefly and mention that /cmd changeset is available."
        )
    return (
        f"{prefix}Produce the changeset and independent review for scope base={base}. "
        f"Write one outcome per explicit requirement. {_ACCEPTANCE} "
        "First call changeset_evidence to get session evidence ids, then call "
        "changeset_record to record the changeset, "
        f'base: "{base}", citing only evidence ids returned by changeset_evidence. '
        "Then do an independent review for missing outcomes and unsupported passes. "
        "Do not reuse the development changeset's "
        "conclusions; verify the git diff, original requirement, and evidence yourself, "
        f'then call review_record, base: "{base}", citing only ids returned by '
        "changeset_evidence. Do not modify project files in this turn. When done, "
        "summarize briefly and mention that /cmd changeset is available for viewing or "
        "actions."
    )


__all__ = (
    "CHANGESET_KIND",
    "METHOD_TEXT",
    "REVIEW_KIND",
    "ChangeVersion",
    "ChangesetError",
    "Requirement",
    "change_version",
    "changeset_pr_prompt",
    "changeset_task_prompt",
    "collect_evidence",
    "commit_subject",
    "current_records",
    "fork_point",
    "has_worktree_changes",
    "is_fresh_record",
    "is_pr_create_command",
    "latest_changeset",
    "latest_review",
    "latest_review_verdict",
    "parse_changeset",
    "parse_review",
    "pr_url_from_output",
    "publish_mr",
    "publish_pr",
    "record_changeset",
    "record_review",
    "render_changeset",
    "render_commit",
    "render_pr_body",
    "render_review",
    "requirement_from",
    "requirement_turns",
)
