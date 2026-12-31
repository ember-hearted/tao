"""PR 模式的后端能力: 主分支上获取与合并 PR, 并整理对应 Worktree 和开发会话。

PR 列表用 GitHub CLI 读取, 再按分支名匹配本机 Worktree, 按会话头目录和已记录的
PR 地址匹配开发会话. 清理动作由用户确认后执行, 不强制删掉有改动的 Worktree。
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agent.entry import MessageEntry, SessionEntry
from agent.session import SessionBackend, SessionError, SessionStore
from agent.titles import title_from_entries
from ai.message import (
    AssistantMessage,
    JsonValue,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.process import spawn, tool_environment

from .changeset import is_pr_create_command, pr_url_from_output
from .worktrees import _git, branch_status, cleanup_worktree

MAIN_BRANCHES = ("main", "master")
_CLI_TIMEOUT = 30
_JOB_HEADER = re.compile(r"\[job_id=([0-9a-f]+) status=(running|completed)\]")
_PR_LIST_FIELDS = "number,title,headRefName,baseRefName,isDraft,mergeable,url"
_PR_VIEW_FIELDS = "number,headRefName,headRefOid,baseRefName,url,state,isCrossRepository"


def is_main_branch(cwd: Path) -> bool:
    """当前目录是否停在主分支: main, master, 或远端默认分支同名本地分支。"""
    branch, _ = branch_status(cwd)
    if branch is None:
        return False
    if branch in MAIN_BRANCHES:
        return True
    try:
        remote = _git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    except OSError:
        return False
    return branch == remote.split("/", 1)[-1]


def _run(cwd: Path, argv: Sequence[str], missing: str) -> tuple[int, str, str]:
    env = tool_environment()
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        with spawn(list(argv), cwd=str(cwd), env=env) as process:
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


def _gh_json(cwd: Path, args: Sequence[str]) -> JsonValue:
    code, out, err = _run(cwd, ["gh", *args], "未找到 gh 命令, 请先安装 GitHub CLI")
    if code:
        raise OSError(err.strip()[-500:] or out.strip()[-500:] or "gh 命令失败")
    try:
        return json.loads(out)
    except ValueError as error:
        raise OSError("无法解析 gh 输出") from error


def open_prs(cwd: Path) -> list[dict[str, JsonValue]]:
    raw = _gh_json(
        cwd,
        ["pr", "list", "--state", "open", "--limit", "50", "--json", _PR_LIST_FIELDS],
    )
    if not isinstance(raw, list):
        raise OSError("无法解析 PR 列表")
    return [row for row in raw if isinstance(row, dict)]


def created_prs(entries: Sequence[SessionEntry]) -> list[tuple[str, int]]:
    """按调用 ID 匹配创建命令与成功结果, 返回每个已提交 PR 与其后的用户轮数。"""
    calls: set[str] = set()
    jobs: set[str] = set()
    found: dict[str, int] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, MessageEntry):
            continue
        message = entry.message
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if not isinstance(block, ToolCall) or block.name != "bash":
                    continue
                if is_pr_create_command(block.arguments.get("command")):
                    calls.add(block.id)
        if not isinstance(message, ToolResultMessage):
            continue
        if message.tool_name == "bash" and message.tool_call_id in calls:
            calls.remove(message.tool_call_id)
            if message.is_error:
                continue
            output = _joined_text(message.content)
            if (job := _JOB_HEADER.match(output)) and job[2] == "running":
                jobs.add(job[1])
                continue
        elif message.tool_name == "job_output" and jobs and not message.is_error:
            output = _joined_text(message.content)
            job = _JOB_HEADER.match(output)
            if not job or job[1] not in jobs or job[2] != "completed":
                continue
            jobs.remove(job[1])
        else:
            continue
        if (url := pr_url_from_output(output)) is not None:
            found.pop(url, None)
            found[url] = index
    return [(url, followup_turns(entries, index)) for url, index in found.items()]


def followup_turns(entries: Sequence[SessionEntry], index: int) -> int:
    return sum(
        1
        for entry in entries[index + 1 :]
        if isinstance(entry, MessageEntry)
        and isinstance(entry.message, UserMessage)
        and not entry.message.settings_notice
    )


def _joined_text(content: Sequence[object]) -> str:
    return "".join(block.text for block in content if isinstance(block, TextContent))


def worktrees(cwd: Path) -> dict[str, Path]:
    """分支名到本机 Worktree 目录的映射。"""
    out = _git(cwd, "worktree", "list", "--porcelain")
    found: dict[str, Path] = {}
    path: Path | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line.startswith("branch refs/heads/") and path is not None:
            found[line.removeprefix("branch refs/heads/")] = path
    return found


@dataclass(frozen=True, slots=True)
class SessionRef:
    path: Path
    title: str
    cwd: str
    urls: tuple[str, ...]


def sessions(backend: SessionBackend | None) -> list[SessionRef]:
    if backend is None:
        return []
    refs: list[SessionRef] = []
    for _mtime, _name, path, _size in backend.files(archived=False):
        try:
            store = SessionStore(path, cwd=str(path.parent), backend=backend)
            header = store.header
            if header is None:
                continue
            entries = store.entries()
        except (OSError, SessionError, ValueError):
            continue
        title = title_from_entries(entries)
        urls = tuple(url for url, _turns in created_prs(entries))
        refs.append(
            SessionRef(
                path=path,
                title=title.text if title is not None else path.stem,
                cwd=header.cwd,
                urls=urls,
            )
        )
    return refs


def _same_or_inside(value: str | Path, root: Path) -> bool:
    try:
        return Path(value).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _sessions_for(
    url: str | None,
    worktree: Path | None,
    refs: Sequence[SessionRef],
) -> list[SessionRef]:
    matched: list[SessionRef] = []
    for ref in refs:
        by_url = url is not None and url in ref.urls
        by_tree = worktree is not None and _same_or_inside(ref.cwd, worktree)
        if by_url or by_tree:
            matched.append(ref)
    return matched


def _text(data: dict[str, JsonValue], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def list_prs(cwd: Path, backend: SessionBackend | None) -> str:
    """获取打开的 PR, 返回 Markdown 无序列表, 带分支, Worktree 与对应对话。"""
    if not is_main_branch(cwd):
        raise OSError("PR 模式需要在主分支上使用")
    prs = open_prs(cwd)
    if not prs:
        return "没有打开的 PR。"
    refs = sessions(backend)
    trees = worktrees(cwd)
    lines: list[str] = []
    for item in prs:
        number = item.get("number")
        title = _text(item, "title")
        head = _text(item, "headRefName")
        url = _text(item, "url")
        tree = trees.get(head)
        linked = _sessions_for(url or None, tree, refs)
        parts = [f"#{number} {title}".strip(), f"分支 `{head or '未知'}`"]
        if tree is not None:
            parts.append(f"Worktree `{tree}`")
        if linked:
            parts.append("对话 " + "、".join(f"`{ref.title}`" for ref in linked))
        else:
            parts.append("无对应对话")
        lines.append("- " + " · ".join(parts))
    return "\n".join(lines)


def merge_pr(cwd: Path, number: int, method: str = "merge") -> str:
    if not is_main_branch(cwd):
        raise OSError("PR 模式需要在主分支上合并 PR")
    if number <= 0:
        raise ValueError("PR number 必须是正整数")
    if method not in ("merge", "squash", "rebase"):
        raise ValueError("method 只能是 merge、squash 或 rebase")
    code, out, err = _run(
        cwd,
        ["gh", "pr", "merge", str(number), f"--{method}"],
        "未找到 gh 命令, 请先安装 GitHub CLI",
    )
    if code:
        raise OSError(err.strip()[-500:] or out.strip()[-500:] or f"合并 PR #{number} 失败")
    detail = out.strip().splitlines()[-1] if out.strip() else ""
    suffix = f": {detail}" if detail else ""
    return f"已合并 PR #{number}{suffix}"


@dataclass(frozen=True, slots=True)
class _MergedBranch:
    name: str
    oid: str
    local: bool
    remote: bool

    @property
    def ref(self) -> str:
        return f"refs/heads/{self.name}"


def _origin_matches(remote: str, pr_url: str, number: int) -> bool:
    remote = re.sub(r"^git@([a-zA-Z0-9.-]+):", r"ssh://git@\1/", remote)
    match = re.fullmatch(
        r"(?:https://|ssh://git@)([a-zA-Z0-9.-]+)/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+?)(?:\.git)?/?",
        remote,
    )
    if not match:
        return False
    expected = f"https://{match[1]}/{match[2]}/pull/{number}"
    return pr_url.casefold() == expected.casefold()


def _verified_branch(
    cwd: Path, number: int, raw: dict[str, JsonValue], branch: str
) -> _MergedBranch:
    if raw.get("number") != number or raw.get("state") != "MERGED":
        raise OSError("没有确认 PR 已合并, 未清理")
    if raw.get("isCrossRepository") is not False:
        raise OSError("无法确认 PR 来自同一仓库, 未清理")
    oid = _text(raw, "headRefOid")
    if not re.fullmatch("[0-9a-f]{40}", oid) or oid == "0" * 40:
        raise OSError("未取得 PR 合并时的提交, 未清理")
    base = _text(raw, "baseRefName")
    if not base or branch != raw.get("headRefName") or branch == base:
        raise OSError("分支与 PR 的开发分支不符, 未清理")
    _git(cwd, "check-ref-format", "--branch", branch)
    for flags in ((), ("--push",)):
        origin = _git(cwd, "remote", "get-url", *flags, "--all", "origin")
        if not _origin_matches(origin, _text(raw, "url"), number):
            raise OSError("无法确认 origin 与 PR 属于同一仓库, 未清理")

    ref = f"refs/heads/{branch}"
    local = _git(cwd, "for-each-ref", "--format=%(objectname) %(refname)%(symref)", ref)
    if local and local != f"{oid} {ref}":
        raise OSError("本地分支与 PR 合并时的提交不符, 未清理")
    refs = _git(cwd, "ls-remote", "--symref", "origin", "HEAD", ref, timeout=60)
    remote = False
    for line in refs.splitlines():
        value, _, key = line.partition("\t")
        if key == "HEAD" and value == f"ref: {ref}":
            raise OSError("远端默认分支不能清理")
        if key == ref:
            if value != oid:
                raise OSError("远端分支与 PR 合并时的提交不符, 未清理")
            remote = True
    return _MergedBranch(branch, oid, bool(local), remote)


def _delete_branch(cwd: Path, branch: _MergedBranch) -> list[str]:
    lines: list[str] = []
    if branch.local:
        try:
            if branch.name in worktrees(cwd):
                raise OSError("分支仍被 Worktree 使用")
            _git(cwd, "update-ref", "--no-deref", "-d", branch.ref, branch.oid, timeout=30)
        except OSError as error:
            lines.append(f"- 本地分支 `{branch.name}` 未删除: {error}")
            return lines
        lines.append(f"- 已删除本地分支 `{branch.name}`")
    if not branch.remote:
        return lines
    try:
        _git(
            cwd,
            "push",
            f"--force-with-lease={branch.ref}:{branch.oid}",
            "origin",
            f":{branch.ref}",
            timeout=60,
        )
    except OSError as error:
        lines.append(f"- 远端分支 `origin/{branch.name}` 未删除: {error}")
    else:
        lines.append(f"- 已删除远端分支 `origin/{branch.name}`")
    return lines


def cleanup_pr(
    cwd: Path,
    backend: SessionBackend | None,
    *,
    number: int | None = None,
    branch: str | None = None,
    url: str | None = None,
    archive_session: bool = False,
    remove_worktree: bool = False,
    current_session: str | None = None,
    configure_worktree: bool = True,
) -> str:
    """归档开发对话, 清理本地与远端分支和 Worktree; 不强制删除有改动的 Worktree。"""
    if not is_main_branch(cwd):
        raise OSError("PR 模式需要在主分支上使用")
    if not archive_session and not remove_worktree:
        return "未选择归档对话或清理 Worktree。"
    verified = None
    if branch is None or remove_worktree:
        if number is None or number <= 0:
            raise ValueError("查询或清理分支需要有效的 PR 编号")
        raw = _gh_json(cwd, ["pr", "view", str(number), "--json", _PR_VIEW_FIELDS])
        if not isinstance(raw, dict):
            raise OSError("无法解析 PR 内容")
        if branch is None:
            branch = _text(raw, "headRefName") or None
        if url is None or remove_worktree:
            url = _text(raw, "url") or None
        if remove_worktree and branch:
            verified = _verified_branch(cwd, number, raw, branch)
    if not branch:
        raise OSError("无法确定 PR 对应的分支")
    if branch in MAIN_BRANCHES:
        raise OSError("主分支不是 PR 的开发分支")
    trees = worktrees(cwd)
    tree = trees.get(branch)
    refs = sessions(backend)
    linked = _sessions_for(url, tree, refs)
    current = Path(current_session).resolve() if current_session else None
    targets = [ref for ref in linked if ref.path.resolve() != current]
    if configure_worktree and tree is not None and (remove_worktree or targets):
        cleanup_worktree(cwd, tree, removing=remove_worktree)
    lines: list[str] = []
    if archive_session:
        if backend is None:
            lines.append("- 当前宿主不支持会话归档")
        else:
            archived: list[str] = []
            for ref in targets:
                try:
                    if backend.is_archived(ref.path):
                        continue
                    backend.set_archived(ref.path, True)
                except (OSError, SessionError, ValueError) as error:
                    lines.append(f"- 归档对话 `{ref.title}` 失败: {error}")
                    continue
                archived.append(ref.title)
            if archived:
                lines.append("- 已归档对话 " + "、".join(f"`{title}`" for title in archived))
            elif not linked:
                lines.append("- 没有找到对应的开发对话")
            elif not targets:
                lines.append("- 当前会话不归档")
            else:
                lines.append("- 对应对话已经归档")
    if verified is not None:
        root = Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve()
        if tree is None:
            lines.append(f"- 没有找到分支 `{branch}` 对应的 Worktree")
            lines.extend(_delete_branch(cwd, verified))
        elif tree.resolve() == root:
            lines.append("- 主工作区不是 PR 的 Worktree, 未清理")
        else:
            try:
                if (
                    not verified.local
                    or _git(tree, "symbolic-ref", "HEAD") != verified.ref
                    or _git(tree, "rev-parse", "HEAD") != verified.oid
                ):
                    raise OSError("Worktree 已发生变化")
                _git(cwd, "worktree", "remove", str(tree), timeout=60)
            except OSError as error:
                lines.append(f"- 清理 Worktree `{tree}` 失败: {error}")
            else:
                lines.append(f"- 已清理 Worktree `{tree}`")
                lines.extend(_delete_branch(cwd, verified))
    return "\n".join(lines) if lines else "没有可清理的内容。"


__all__ = (
    "MAIN_BRANCHES",
    "SessionRef",
    "cleanup_pr",
    "created_prs",
    "followup_turns",
    "is_main_branch",
    "list_prs",
    "merge_pr",
    "open_prs",
    "sessions",
    "worktrees",
)
