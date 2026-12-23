"""Git 工作树归属会话, 服务工作区和进程目录保持不变。"""

from __future__ import annotations

import contextlib
import re
import subprocess
from pathlib import Path
from uuid import uuid4

from agent.entry import CustomEntry
from agent.session import SessionError, SessionStore
from ai.process import spawn, tool_environment


def _git(cwd: Path, *args: str, timeout: int = 4) -> str:
    env = {k: v for k, v in tool_environment().items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    with spawn(["git", *args], cwd=str(cwd), env=env) as process:
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.communicate()
            raise OSError("Git 操作超时") from error
        if process.returncode:
            raise OSError(err.decode(errors="replace").strip()[-500:] or "Git 操作失败")
        return out.decode(errors="replace").rstrip("\r\n")


def branch_status(cwd: Path) -> tuple[str | None, bool]:
    try:
        inside, commit, ref = _git(
            cwd, "rev-parse", "--is-inside-work-tree", "HEAD", "--symbolic-full-name", "HEAD"
        ).splitlines()
        if inside != "true":
            return None, False
        if ref == "HEAD":
            return f"HEAD · {commit[:10]}", True
        return ref.removeprefix("refs/heads/"), True
    except (OSError, ValueError):
        try:
            # 新仓库可能只有符号引用, 还没有可检出的提交。
            return _git(cwd, "symbolic-ref", "--short", "HEAD"), False
        except OSError:
            return None, False


def _root() -> Path:
    # ~/.tao 是受保护的配置目录, 不能在其中放可写的源码。
    return Path.home() / ".tao-worktrees"


def _repo(cwd: Path) -> tuple[Path, Path]:
    root, common = _git(
        cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"
    ).splitlines()
    return Path(root).resolve(), Path(common).resolve()


def session_cwd(workspace: str, session: SessionStore) -> str:
    """只恢复本应用建立、与当前工作区同仓库同子目录的工作树。"""
    entries = session.entries()
    first = entries[0] if entries else None
    if not isinstance(first, CustomEntry) or first.custom_kind != "tao.worktree":
        return workspace
    header = session.header
    assert header is not None
    path = Path(header.cwd)
    try:
        if path.is_relative_to(_root()) and path.resolve().is_relative_to(_root().resolve()):
            root, common = _repo(Path(workspace))
            tree, linked = _repo(path)
            if (
                common == linked
                and tree.parent == _root().resolve()
                and re.fullmatch(r"[0-9a-f]{12}", tree.name)
                and path.resolve().relative_to(tree) == Path(workspace).resolve().relative_to(root)
            ):
                return str(path.resolve())
    except (ValueError, OSError):
        pass
    raise SessionError(f"会话的 Worktree 已移除或不属于此工作区, 请检查 {path}")


def create_worktree(workspace: str) -> Path:
    cwd = Path(workspace).resolve()
    root, _ = _repo(cwd)
    relative = cwd.relative_to(root)
    ident = uuid4().hex[:12]
    tree = _root() / ident
    tree.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if relative.parts:
        kind = _git(cwd, "cat-file", "-t", f"HEAD:{relative.as_posix()}")
        if kind != "tree":
            raise OSError("当前子目录不在 HEAD 中")
    _git(cwd, "worktree", "add", "-b", f"tao/{ident}", str(tree), "HEAD", timeout=60)
    return tree / relative


def rollback_worktree(workspace: str, cwd: Path) -> None:
    """仅撤销未能绑定会话的全新工作树。Git 拒绝移除时保留现场。"""
    with contextlib.suppress(OSError, ValueError):
        tree = _root() / cwd.relative_to(_root()).parts[0]
        repo = Path(workspace)
        _git(repo, "worktree", "remove", str(tree))
        _git(repo, "branch", "-d", f"tao/{tree.name}")
