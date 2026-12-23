"""当前会话目录的 Git 变更统计, 不返回文件内容。"""

from contextlib import suppress
from pathlib import Path

from ai.message import JsonValue

from ..worktrees import _git, branch_status

_MAX_FILES = 500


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
