"""任务投影。日志提交后快照可丢弃或重建, revision 是最后一条任务事件的 seq。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol, Self, cast, runtime_checkable

from ai.message import JsonValue

from .entry import Event


class TaskConflict(Exception):
    """另一位写者已改变任务板。"""


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    session_id: str
    revision: int
    data: dict[str, JsonValue]

    def validate_commit(self, session_id: str, event: Event) -> None:
        if self.session_id != session_id or self.revision != event.seq:
            raise TaskConflict

    def encode(self, source: tuple[int, ...] | None = None) -> str:
        body: dict[str, object] = dict(
            version=1, session_id=self.session_id, revision=self.revision, data=self.data
        )
        if source is not None:
            body["source"] = source
        body["checksum"] = _checksum(body)
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def decode(cls, raw: str) -> Self:
        body = cast(JsonValue, json.loads(raw))
        if not isinstance(body, dict):
            raise ValueError("任务快照需要对象")
        return cls.from_dict(body)

    @classmethod
    def from_dict(cls, body: dict[str, JsonValue]) -> Self:
        if body.get("version") != 1:
            raise ValueError("无法识别任务快照版本")
        if body.pop("checksum", None) != _checksum(body):
            raise ValueError("任务快照校验失败")
        ident, revision, data = body.get("session_id"), body.get("revision"), body.get("data")
        if not isinstance(ident, str) or type(revision) is not int or not isinstance(data, dict):
            raise ValueError("任务快照字段不完整")
        return cls(ident, revision, data)


def _checksum(body: object) -> str:
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


type Rebuild = Callable[[str, list[Event]], TaskSnapshot]
type Project = Callable[[Event], TaskSnapshot]


@runtime_checkable
class TaskBackend(Protocol):
    def load_tasks(self, path: Path, rebuild: Rebuild) -> TaskSnapshot | None: ...
    def append_task(
        self, path: Path, event: Event, expected_revision: int, project: Project
    ) -> Event: ...


def task_path(path: Path) -> Path:
    """默认目录与会话工作区布局对齐, 自定义目录中的快照跟随会话。"""
    parent = path.parent
    if parent.parent.name == "workspaces" and parent.parent.parent.name == "sessions":
        root = parent.parents[2] / "tasks" / "workspaces" / parent.name
    else:
        root = parent / ".tasks"
    return root / (path.stem + ".json")


@dataclass(frozen=True, slots=True)
class TaskCursor:
    path: Path
    session_id: str
    source: tuple[int, int, int, int]
    snapshot: TaskSnapshot | None

    def save(self) -> None:
        if self.snapshot is None:
            return
        target = task_path(self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = self.snapshot.encode(self.source)
        name: Path | None = None
        try:
            with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                name = Path(tmp.name)
                tmp.write(raw.encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(name, target)
        finally:
            if name is not None:
                name.unlink(missing_ok=True)


def log_position(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _events(path: Path, offset: int = 0) -> Iterator[Event]:
    with path.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if b"team/task" in line:
                data = json.loads(line)
                if data.get("type") == "team/task":
                    yield Event.from_dict(data)


def task_revision(source: TaskCursor | list[Event]) -> int:
    if isinstance(source, TaskCursor):
        return source.snapshot.revision if source.snapshot else 0
    return (source[-1].seq or 0) if source else 0


def read_snapshot(
    path: Path, session_id: str, previous: TaskCursor | None
) -> TaskCursor | list[Event]:
    """在写锁内检查日志位置。普通消息追加只扫描新增字节, 不重放任务历史。"""
    source = log_position(path)
    if previous and previous.path == path and previous.session_id == session_id:
        position = previous.source
        if position == source:
            return previous
        if (
            position[:2] == source[:2]
            and position[2] < source[2]
            and next(_events(path, position[2]), None) is None
        ):
            return TaskCursor(path, session_id, source, previous.snapshot)
    try:
        body = cast(JsonValue, json.loads(task_path(path).read_bytes()))
        if isinstance(body, dict) and body.get("source") == list(source):
            snapshot = TaskSnapshot.from_dict(body)
            if snapshot.session_id == session_id:
                return TaskCursor(path, session_id, source, snapshot)
    except (OSError, ValueError):
        pass
    return list(_events(path))
