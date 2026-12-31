"""用户主会话索引。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

from ai.message import JsonValue

from .session import JsonlBackend, SessionBackend, SessionError, SessionFile, SessionStore


class SessionIndex:
    """旧版子会话和用户分支曾共用 .fork-<id> 文件名, 以父日志里的身份为准。"""

    def __init__(self, backend: SessionBackend) -> None:
        self.backend = backend
        self._children: dict[SessionFile, frozenset[Path]] = {}

    def primary(self, *, archived: bool = False) -> list[SessionFile]:
        files = self.backend.files(archived=archived)
        if not any(re.search(r"\.[^.]+-[0-9a-f]{32}$", path.stem) for _, _, path, _ in files):
            self._children = {}
            return files
        # 每次只发布完整快照, 并发请求不共享可变集合。键包含修改时间和大小。
        previous = self._children
        current: dict[SessionFile, frozenset[Path]] = {}
        children: set[Path] = set()
        for row in self.backend.files(archived=None):
            found = previous.get(row)
            if found is None:
                try:
                    found = frozenset(self._child_paths(row[2]))
                except (OSError, ValueError):
                    continue
            current[row] = found
            children.update(found)
        self._children = current
        return [row for row in files if row[2] not in children]

    def members(self) -> Iterator[SessionStore]:
        """只列出可用于派工的工作区会话。"""
        for _, _, path, _ in self.primary():
            if (
                path.name.startswith("im-")
                or path.is_symlink()
                or path.resolve().parent != self.backend.directory
            ):
                continue
            try:
                session = SessionStore(path, cwd="", backend=self.backend)
                if session.header:
                    yield session
            except (OSError, SessionError, ValueError):
                continue

    def _child_paths(self, parent: Path) -> Iterator[Path]:
        marker = "subagent/descriptor"
        if isinstance(self.backend, JsonlBackend):
            lines = self.backend.lines(parent, containing=marker)
        else:
            lines = (line for line in self.backend.lines(parent) if marker in line)
        for line in lines:
            try:
                event: JsonValue = json.loads(line)
            except ValueError:
                return
            if not isinstance(event, dict) or event.get("type") != marker:
                continue
            payload = event.get("payload")
            child = payload.get("session_path") if isinstance(payload, dict) else None
            if isinstance(child, str):
                yield Path(child)
