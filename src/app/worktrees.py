"""Git 工作树归属会话, 服务工作区和进程目录保持不变。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

from agent.entry import CustomEntry
from agent.lead import LeadStore
from agent.session import SessionBackend, SessionError, SessionStore
from ai.process import spawn, tool_environment

from .settings import worktree_config
from .worktree_plan import load_plan, run_hook, trust_file

WORKTREE_DIR = ".worktree"
WORKTREE_EXCLUDE = "/.worktree/"


def _git_raw(cwd: Path, *args: str, timeout: int = 4) -> bytes:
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
        return out


def _git(cwd: Path, *args: str, timeout: int = 4) -> str:
    return _git_raw(cwd, *args, timeout=timeout).decode(errors="replace").rstrip("\r\n")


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


def _home_root() -> Path:
    # ~/.tao 是受保护的配置目录, 不能在其中放可写的源码。
    return Path.home() / ".tao-worktrees"


def _workspace_root(root: Path) -> Path:
    return root / WORKTREE_DIR


def _base_root(root: Path) -> Path:
    """按设置选工作树存放目录; 读不到设置或值无效时落在工作区 .worktree."""
    if worktree_config() == "home":
        return _home_root()
    return _workspace_root(root)


def _candidate_roots(root: Path) -> tuple[Path, ...]:
    """恢复与回滚同时认工作区 .worktree 与旧默认 ~/.tao-worktrees."""
    return (_workspace_root(root), _home_root())


def _repo(cwd: Path) -> tuple[Path, Path]:
    root, common = _git(
        cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"
    ).splitlines()
    return Path(root).resolve(), Path(common).resolve()


def _exclude_workspace_dir(common: Path) -> None:
    """把工作区里的 .worktree 排除出主仓库状态, 不改用户的 .gitignore."""
    path = common / "info" / "exclude"
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        if WORKTREE_EXCLUDE in text.splitlines():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            if text and not text.endswith("\n"):
                file.write("\n")
            file.write(f"{WORKTREE_EXCLUDE}\n")
    except OSError:
        return


def session_cwd(workspace: str, session: SessionStore) -> str:
    """优先恢复会话自己的 Worktree, 不存在或失效时回到工作区当前分支。"""
    entries = session.entries()
    first = entries[0] if entries else None
    if not isinstance(first, CustomEntry) or first.custom_kind != "tao.worktree":
        return workspace
    header = session.header
    assert header is not None
    path = Path(header.cwd)
    try:
        root, common = _repo(Path(workspace))
        tree, linked = _repo(path)
        resolved = path.resolve()
        for base in _candidate_roots(root):
            if not (path.is_relative_to(base) and resolved.is_relative_to(base.resolve())):
                continue
            if (
                common == linked
                and tree.parent == base.resolve()
                and re.fullmatch(r"[0-9a-f]{12}", tree.name)
                and resolved.relative_to(tree) == Path(workspace).resolve().relative_to(root)
            ):
                return str(resolved)
    except (ValueError, OSError):
        pass
    return workspace


def _stage_ignored(root: Path, tree: Path, path: Path, *, shared: bool) -> None:
    source, dest = root / path, tree / path
    if source.resolve() != source or dest.resolve() != dest or dest.exists(follow_symlinks=False):
        return
    if shared:
        if not source.is_dir() or (source / ".git").exists():
            return
    elif not source.is_file() or source.stat().st_nlink != 1:
        return
    try:
        for base in (root, tree):
            _git(base, "check-ignore", "-q", "--", path.as_posix())
            if shared and _git(base, "--literal-pathspecs", "ls-files", "--", path.as_posix()):
                return
    except OSError:
        return
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if shared:
        dest.symlink_to(source, target_is_directory=True)
    else:
        with (
            source.open("rb") as src,
            open(dest, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as dst,
        ):
            shutil.copyfileobj(src, dst)


def cleanup_session_worktree(workspace: str, path: Path, backend: SessionBackend) -> None:
    if not trust_file().is_file():
        return
    try:
        store = SessionStore(path, cwd=workspace, backend=backend)
        cwd = session_cwd(workspace, store)
    except (SessionError, OSError, ValueError):
        return
    if cwd != workspace:
        with LeadStore(backend.directory, backend=backend).archive_guard(path):
            cleanup_worktree(Path(workspace), Path(cwd))


def cleanup_worktree(workspace: Path, cwd: Path, *, removing: bool = False) -> None:
    root, common = _repo(workspace)
    plan = load_plan(root)
    if not plan.cleanup:
        return
    tree, linked = _repo(cwd)
    if (
        common == linked
        and tree.parent in _candidate_roots(root)
        and re.fullmatch(r"[0-9a-f]{12}", tree.name)
        and _git(tree, "symbolic-ref", "HEAD") == f"refs/heads/tao/{tree.name}"
    ):
        if removing and _git(tree, "status", "--porcelain", "--untracked-files=all"):
            raise OSError("Worktree 有未提交的修改, 已跳过清理")
        asyncio.run(run_hook(tree, plan.cleanup, "cleanup"))


def create_worktree(workspace: str, *, configure: bool = True) -> Path:
    cwd = Path(workspace).resolve()
    root, common = _repo(cwd)
    relative = cwd.relative_to(root)
    ident = uuid4().hex[:12]
    tree = _base_root(root) / ident
    if tree.parent.resolve() != tree.parent:
        raise OSError("Worktree 存放目录不能是符号链接")
    if tree.parent == _workspace_root(root):
        _exclude_workspace_dir(common)
    tree.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if relative.parts:
        kind = _git(cwd, "cat-file", "-t", f"HEAD:{relative.as_posix()}")
        if kind != "tree":
            raise OSError("当前子目录不在 HEAD 中")
    _git(cwd, "worktree", "add", "-b", f"tao/{ident}", str(tree), "HEAD", timeout=60)
    if configure:
        try:
            plan = load_plan(root)
            for path in plan.shared:
                _stage_ignored(root, tree, path, shared=True)
            for path in plan.include:
                _stage_ignored(root, tree, path, shared=False)
            if plan.setup:
                asyncio.run(run_hook(tree, plan.setup, "setup"))
        except (OSError, ValueError) as error:
            rollback_worktree(workspace, tree)
            raise OSError(f"{error}, 工作树路径 {tree}") from error
    return tree / relative


def rollback_worktree(workspace: str, cwd: Path) -> None:
    """仅撤销未能绑定会话的全新工作树。Git 拒绝移除时保留现场。"""
    with contextlib.suppress(OSError, ValueError):
        repo = Path(workspace)
        root, _ = _repo(repo)
        resolved = cwd.resolve()
        for base in _candidate_roots(root):
            resolved_base = base.resolve()
            if not resolved.is_relative_to(resolved_base):
                continue
            tree = resolved_base / resolved.relative_to(resolved_base).parts[0]
            _git(repo, "worktree", "remove", str(tree))
            _git(repo, "branch", "-d", f"tao/{tree.name}")
            return
