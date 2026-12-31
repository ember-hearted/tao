"""受信任仓库的 Worktree 初始化和清理。"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ai.process import spawn, tool_environment

HOOK_TIMEOUT = 60


def _read(path: Path) -> str:
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 65536:
            return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        pass
    return ""


def _argv(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items = cast(list[object], value)
    if all(isinstance(item, str) and item.strip() and "\0" not in item for item in items):
        return tuple(cast(list[str], items))
    return ()


def _paths(value: object) -> tuple[Path, ...]:
    if not isinstance(value, list):
        return ()
    paths: list[Path] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or any(c in item for c in ("\0", "\\", ":")):
            continue
        path = Path(item.strip())
        if not path.parts or path.anchor:
            continue
        if any(part.casefold() in {"..", ".git", ".tao", ".worktree"} for part in path.parts):
            continue
        paths.append(path)
    return tuple(paths)


@dataclass(frozen=True, slots=True)
class WorktreePlan:
    setup: tuple[str, ...] = ()
    cleanup: tuple[str, ...] = ()
    shared: tuple[Path, ...] = ()
    include: tuple[Path, ...] = ()


def trust_file() -> Path:
    return Path.home() / ".tao" / "trusted-worktrees"


def load_plan(root: Path) -> WorktreePlan:
    trusted = _read(trust_file()).splitlines()
    if str(root) not in trusted:
        return WorktreePlan()
    try:
        table = tomllib.loads(_read(root / "tao.toml")).get("worktree")
    except (ValueError, RecursionError):
        table = None
    options = cast(dict[str, object], table) if isinstance(table, dict) else {}
    files = _read(root / ".worktreeinclude").splitlines()
    return WorktreePlan(
        setup=_argv(options.get("setup")),
        cleanup=_argv(options.get("cleanup")),
        shared=_paths(options.get("shared")),
        include=_paths([line for line in files if not line.lstrip().startswith("#")]),
    )


async def run_hook(tree: Path, command: tuple[str, ...], name: str) -> None:
    env = {k: v for k, v in tool_environment().items() if not k.upper().startswith("GIT_")}
    program = tree / command[0] if os.path.dirname(command[0]) else Path(command[0])
    exe = shutil.which(str(program), path=env.get("PATH"))
    if not exe:
        raise OSError(f"Worktree {name} 找不到命令 {command[0]}")
    with tempfile.TemporaryDirectory() as temp:
        async with spawn(
            [exe, *command[1:]], cwd=str(tree), env=env, log=Path(temp) / "output", grace=1
        ) as poll:
            try:
                async with asyncio.timeout(HOOK_TIMEOUT):
                    while (code := poll()) is None:
                        await asyncio.sleep(0.05)
            except TimeoutError as error:
                raise OSError(f"Worktree {name} 超时") from error
            if code:
                raise OSError(f"Worktree {name} 失败, 退出码 {code}")
