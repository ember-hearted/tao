"""评审来源: 当前会话目录的 Git 变更统计, 以及已提交 PR 的说明和文件统计。"""

import json
import re
import subprocess
from contextlib import suppress
from pathlib import Path

from ai.message import JsonValue
from ai.process import spawn, tool_environment

from ..worktrees import _git, branch_status

_MAX_FILES = 500
_PR_URL = re.compile(r"https://github\.com/[\w-]+/[\w.-]+/pull/[1-9][0-9]*", re.ASCII)
_PR_FIELDS = "number,title,body,state,headRefName,baseRefName,additions,deletions,files"


def _text(data: dict[str, JsonValue], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _count(data: dict[str, JsonValue], key: str) -> int | None:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def review_pr(cwd: Path, url: str) -> dict[str, JsonValue]:
    """用本机 gh 读取已提交 PR 的标题, 正文和文件统计。"""
    if not _PR_URL.fullmatch(url):
        raise OSError("PR 地址无效")
    with spawn(
        ["gh", "pr", "view", url, "--json", _PR_FIELDS], cwd=str(cwd), env=tool_environment()
    ) as process:
        try:
            out, err = process.communicate(timeout=15)
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.communicate()
            raise OSError("读取 PR 超时") from error
        if process.returncode:
            raise OSError(err.decode(errors="replace").strip()[-500:] or "读取 PR 失败")
    try:
        raw: JsonValue = json.loads(out.decode(errors="replace"))
    except ValueError as error:
        raise OSError("无法解析 PR 内容") from error
    if not isinstance(raw, dict):
        raise OSError("无法解析 PR 内容")
    data = raw
    files: list[JsonValue] = []
    raw_files = data.get("files")
    if isinstance(raw_files, list):
        for item in raw_files:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                files.append(
                    {
                        "path": item["path"],
                        "added": _count(item, "additions"),
                        "deleted": _count(item, "deletions"),
                    }
                )
    return {
        "number": _count(data, "number"),
        "url": url,
        "title": _text(data, "title"),
        "body": _text(data, "body"),
        "state": _text(data, "state"),
        "head": _text(data, "headRefName"),
        "base": _text(data, "baseRefName"),
        "additions": _count(data, "additions"),
        "deletions": _count(data, "deletions"),
        "files": files,
    }


def _fork(cwd: Path, head: str) -> tuple[str, str]:
    candidates = ["refs/heads/main", "refs/heads/master", "refs/remotes/origin/main"]
    with suppress(OSError):
        candidates.insert(0, _git(cwd, "symbolic-ref", "refs/remotes/origin/HEAD"))
    for ref in candidates:
        try:
            return ref.removeprefix("refs/heads/"), _git(cwd, "merge-base", head, ref)
        except OSError:
            continue
    raise OSError


def review_scope(cwd: Path, base: str) -> dict[str, JsonValue]:
    branch, committed = branch_status(cwd)
    result: dict[str, JsonValue] = {"branch": branch, "files": [], "truncated": False}
    if not branch:
        result["error"] = "未找到可用的 Git 工作区。"
        return result
    if not committed and base == "branch":
        result["error"] = "当前分支还没有提交。"
        return result
    files: list[JsonValue] = []
    try:
        head = _git(cwd, "rev-parse", "--verify", "HEAD") if committed else ""
        result["head"] = head
        if base == "branch":
            name, fork = _fork(cwd, head)
            result["base"] = f"{name} 分叉点 {fork[:10]} → HEAD"
            revisions = [fork, head]
        else:
            result["base"] = "HEAD → 工作区" if committed else "首次提交前"
            revisions = [head] if head else ["--cached"]
        options = ["-c", "core.fsmonitor=false", "--no-optional-locks"]
        stats = _git(
            cwd,
            *options,
            "diff",
            "--numstat",
            "-z",
            "--relative",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=dirty",
            *revisions,
            "--",
            ".",
        )
        for row in stats.split("\0"):
            if not row or len(files) > _MAX_FILES:
                break
            added, deleted, path = row.split("\t", 2)
            files.append(
                {
                    "path": path,
                    "added": int(added) if added.isdigit() else None,
                    "deleted": int(deleted) if deleted.isdigit() else None,
                }
            )
        if base == "worktree" and len(files) <= _MAX_FILES:
            names = _git(
                cwd, *options, "ls-files", "--others", "--exclude-standard", "-z", "--", "."
            )
            for path in names.split("\0"):
                if not path or len(files) > _MAX_FILES:
                    break
                files.append({"path": path, "added": None, "deleted": None, "untracked": True})
    except (OSError, ValueError):
        result["error"] = (
            "无法比较分支, 请检查主分支和共同祖先。" if base == "branch" else "无法读取工作区变更。"
        )
        return result
    result.update(files=files[:_MAX_FILES], truncated=len(files) > _MAX_FILES)
    return result
