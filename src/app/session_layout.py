"""会话按工作区存放: 目录绑定与旧平铺会话搬迁.

旧版把所有会话平铺在 sessions 根目录下, 与会话属于哪个工作目录无关. 启动时
把能判断归属的旧文件搬进对应的工作区目录, 之后所有读写都落在工作区目录.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from copy import copy
from pathlib import Path
from typing import cast

from agent.session import JsonlBackend, SessionBackend, workspace_sessions_dir
from agent.session_index import SessionIndex

_WORKTREE = re.compile(r"^(?P<base>.+)[\\/]\.worktree[\\/][^\\/]+$")
_PROJECT_PATH = 'project_instructions path="'
_HEAD_LINES = 8
_HEAD_BYTES = 512 * 1024


def scope_session_backend(backend: SessionBackend, cwd: str | Path) -> tuple[SessionBackend, Path]:
    """把后端副本指向 cwd 的工作区目录, 并返回原始 sessions 根."""
    root = backend.directory
    adopt_legacy_sessions(backend)
    scoped = copy(backend)
    scoped.directory = workspace_sessions_dir(root, cwd)
    return scoped, root


def adopt_legacy_sessions(backend: SessionBackend) -> None:
    """把根目录下平铺的旧会话搬进所属工作区目录. 只处理 jsonl 文件存储."""
    if not isinstance(backend, JsonlBackend):
        return
    root = backend.directory
    if not root.is_dir():
        return
    for path in sorted(root.glob("*.jsonl")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            owner = _legacy_owner(path)
            if owner is None:
                continue
            _move_session(path, workspace_sessions_dir(root, owner) / path.name)
        except (OSError, ValueError):
            continue


def _legacy_owner(path: Path) -> Path | None:
    """从文件头 cwd 或会话开头的项目上下文推断归属工作目录."""
    lines = _head_lines(path)
    if not lines:
        return None
    header = _json_line(lines[0])
    cwd = header.get("cwd") if isinstance(header, dict) else None
    owner = _owner_from_path(cwd)
    if owner is not None:
        return owner
    for line in lines[1:]:
        entry = _json_line(line)
        if entry is None:
            continue
        for text in _strings(entry):
            owner = _owner_from_text(text)
            if owner is not None:
                return owner
    return None


def _owner_from_text(text: str) -> Path | None:
    start = text.find(_PROJECT_PATH)
    if start >= 0:
        raw = text[start + len(_PROJECT_PATH) :].split('"', 1)[0]
        if raw:
            owner = _owner_from_path(str(Path(raw).parent))
            if owner is not None:
                return owner
    if "<cwd>" in text:
        raw = text.split("<cwd>", 1)[1].split("</cwd>", 1)[0]
        return _owner_from_path(raw)
    return None


def _owner_from_path(raw: object) -> Path | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or value == ".":
        return None
    path = Path(value)
    if not path.is_absolute():
        return None
    match = _WORKTREE.match(str(path))
    owner = Path(match.group("base")) if match else path
    return owner if owner.is_dir() else None


def _head_lines(path: Path) -> list[str]:
    lines: list[str] = []
    total = 0
    with path.open(encoding="utf-8", errors="replace") as file:
        for _ in range(_HEAD_LINES):
            line = file.readline()
            if not line:
                break
            lines.append(line)
            total += len(line)
            if total > _HEAD_BYTES:
                break
    return lines


def _json_line(line: str) -> dict[str, object] | None:
    try:
        data: object = json.loads(line)
    except ValueError:
        return None
    return cast(dict[str, object], data) if isinstance(data, dict) else None


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in cast(dict[str, object], value).values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            yield from _strings(item)


def _move_session(source: Path, destination: Path) -> None:
    if destination.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)
    marker = source.with_name(source.name + ".archived")
    target = destination.with_name(destination.name + ".archived")
    if marker.is_dir() and not target.exists():
        with contextlib.suppress(OSError):
            marker.rename(target)


__all__ = ("SessionIndex", "adopt_legacy_sessions", "scope_session_backend")
