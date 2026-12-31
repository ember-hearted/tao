"""本机 tao serve 客户端。每次请求独立连接, 允许另一个线程取消正在读取的轮次。"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from typing import cast
from urllib.parse import urlencode, urlsplit

from ai.message import JsonValue

from .web.inputs import MAX_REQUEST_BYTES

type Row = dict[str, JsonValue]


class ClientError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Snapshot:
    session_id: str
    cwd: str
    model: str
    running: bool
    turn_id: str
    messages: list[Row]
    draft: str
    pending: Row | None
    tasks: list[Row]
    error: str
    revision: str = ""
    provider: str = ""
    thinking: str = ""
    approval: str = ""
    approval_locked: bool = False
    session_approval: str = ""
    workspace_approval: str = ""
    default_approval: str = ""
    auto_review: bool = False
    stats: Row = field(default_factory=dict[str, JsonValue])
    draft_thinking: str = ""
    queued: list[Row] = field(default_factory=list[Row])
    can_steer: bool = False
    can_submit: bool = False
    commands: list[Row] = field(default_factory=list[Row])
    issue: Row | None = None
    tool_progress: list[Row] = field(default_factory=list[Row])
    task_cursor: str = ""
    leader: bool = False
    compacting: bool = False
    compaction_result: Row | None = None


@dataclass(frozen=True, slots=True)
class Turn:
    session_id: str
    turn_id: str
    cursor: int
    output: str | None


@dataclass(frozen=True, slots=True)
class Event:
    type: str
    data: Row


def _row(value: JsonValue) -> Row:
    if not isinstance(value, dict):
        raise ClientError("服务返回了无效对象")
    return value


def _rows(value: JsonValue) -> list[Row]:
    if not isinstance(value, list):
        raise ClientError("服务返回了无效列表")
    return [_row(item) for item in value]


def _string(row: Row, key: str, default: str | None = None) -> str:
    value = row.get(key, default)
    if not isinstance(value, str):
        raise ClientError(f"服务响应缺少文本字段 {key}")
    return value


def _cursor(row: Row) -> int:
    value = row.get("cursor")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ClientError("服务返回的事件游标无效")
    return value


class Client:
    include_skills = False

    def __init__(self, url: str = "http://127.0.0.1:8000", workspace: str = "main"):
        try:
            parts = urlsplit(url)
            self.port = parts.port or 80
        except ValueError as error:
            raise ClientError("无效的服务地址") from error
        if (
            parts.scheme != "http"
            or parts.hostname not in ("localhost", "127.0.0.1")
            or parts.username is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
            or parts.port == 0
            or not workspace
        ):
            raise ClientError("请使用本机服务地址, 例如 http://127.0.0.1:8000")
        self.path = "/api/client?" + urlencode({"workspace": workspace})

    def _call(self, method: str, **params: JsonValue) -> Row:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=35)
        try:
            body = json.dumps({"method": method, **params}).encode()
            connection.request("POST", self.path, body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = _row(cast(JsonValue, json.loads(response.read())))
            if response.status != 200:
                raise ClientError(str(result.get("error") or response.reason))
            return result
        except (OSError, HTTPException, ValueError) as error:
            raise ClientError(
                f"无法访问本机 tao 服务 (端口 {self.port}), 请检查 tao serve。{error}"
            ) from error
        finally:
            connection.close()

    def _snapshot(
        self, method: str, previous: Snapshot | None = None, **params: JsonValue
    ) -> Snapshot:
        if self.include_skills:
            params["include_skills"] = True
        if previous is not None:
            params["revision"] = previous.revision
            if previous.task_cursor:
                params["task_cursor"] = previous.task_cursor
        row = self._call(method, **params)
        pending = row.get("pending")
        issue = row.get("issue")
        raw_result = row.get("compaction_result")
        compaction_result = raw_result if isinstance(raw_result, dict) else None
        revision = _string(row, "revision")
        cached = previous if previous is not None and previous.revision == revision else None
        return Snapshot(
            session_id=_string(row, "session_id"),
            cwd=_string(row, "cwd"),
            model=_string(row, "model"),
            running=row.get("running") is True,
            turn_id=_string(row, "turn_id"),
            messages=cached.messages if cached else _rows(row.get("messages")),
            revision=revision,
            draft=_string(row, "draft"),
            pending=None if pending is None else _row(pending),
            tasks=previous.tasks
            if previous
            and row.get("tasks") is None
            and previous.task_cursor == row.get("task_cursor")
            else _rows(row.get("tasks")),
            task_cursor=_string(row, "task_cursor", ""),
            error=_string(row, "error", ""),
            issue=issue if isinstance(issue, dict) else None,
            provider=_string(row, "provider", ""),
            thinking=_string(row, "thinking", ""),
            approval=_string(row, "approval", ""),
            approval_locked=row.get("approval_locked") is True,
            session_approval=_string(row, "session_approval", ""),
            workspace_approval=_string(row, "workspace_approval", ""),
            default_approval=_string(row, "default_approval", ""),
            auto_review=row.get("auto_review") is True,
            stats=cached.stats if cached else _row(row.get("stats", {})),
            draft_thinking=_string(row, "draft_thinking", ""),
            tool_progress=_rows(row.get("tool_progress", [])),
            queued=_rows(row.get("queued", [])),
            can_steer="queued" in row,
            can_submit=row.get("can_submit") is True,
            commands=cached.commands if cached else _rows(row.get("commands", [])),
            leader=row.get("leader") is True,
            compacting=row.get("compacting") is True,
            compaction_result=compaction_result,
        )

    def snapshot(self, previous: Snapshot | None = None) -> Snapshot:
        return self._snapshot("snapshot", previous)

    def sessions(self) -> list[Row]:
        return _rows(self._call("sessions").get("sessions"))

    def lead(self, session_id: str, action: str) -> Row:
        return self._call("lead", session_id=session_id, action=action)

    def new(self) -> Snapshot:
        return self._snapshot("new")

    def load(self, session_id: str) -> Snapshot:
        return self._snapshot("load", session_id=session_id)

    def fork(self, session_id: str, entry_id: str) -> Snapshot:
        return self._snapshot("fork", session_id=session_id, entry_id=entry_id)

    def rewind(self, session_id: str, entry_id: str) -> Snapshot:
        return self._snapshot("rewind", session_id=session_id, entry_id=entry_id)

    def models(self, session_id: str) -> list[str]:
        values = self._call("models", session_id=session_id).get("models")
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ClientError("服务返回了无效模型列表")
        return cast(list[str], values)

    def quick_actions(self, session_id: str) -> list[Row]:
        return _rows(self._call("actions", session_id=session_id).get("actions"))

    def action(self, session_id: str, ident: str, enabled: bool | None = None) -> Row:
        return self._call("action", session_id=session_id, id=ident, enabled=enabled)

    def start(
        self,
        session_id: str,
        text: str,
        *,
        images: list[Row] | None = None,
        files: list[Row] | None = None,
    ) -> Turn:
        row = self._send("start", session_id, text, images, files)
        return self._turn(session_id, row)

    def submit(self, session_id: str, text: str, *, images: list[Row] | None = None) -> Turn | None:
        row = self._send("submit", session_id, text, images)
        return None if row.get("queued") is True else self._turn(session_id, row)

    def _send(
        self,
        method: str,
        session_id: str,
        text: str,
        images: list[Row] | None,
        files: list[Row] | None = None,
        *,
        turn_id: str | None = None,
    ) -> Row:
        params: Row = {"session_id": session_id, "text": text}
        if turn_id is not None:
            params["turn_id"] = turn_id
        if images:
            params["images"] = list(images)
        if files:
            params["files"] = list(files)
        if (images or files) and len(json.dumps({"method": method, **params})) > MAX_REQUEST_BYTES:
            raise ClientError("消息和附件编码后超过 32MB, 请移除部分附件")
        return self._call(method, **params)

    @staticmethod
    def _turn(session_id: str, row: Row) -> Turn:
        return Turn(
            session_id,
            _string(row, "turn_id"),
            _cursor(row),
            _string(row, "output") if "output" in row else None,
        )

    def events(self, turn: Turn) -> Iterator[Event]:
        if turn.output is not None:
            yield Event("message_update", {"delta": turn.output, "thinking": ""})
            yield Event("done", {"cancelled": False})
            return
        cursor = turn.cursor
        answered = None
        cancelled = False
        failure = ""
        while True:
            batch = self._call(
                "events", session_id=turn.session_id, turn_id=turn.turn_id, cursor=cursor
            )
            cancelled |= batch.get("cancelled") is True
            for item in _rows(batch.get("events")):
                kind, data = _string(item, "type"), _row(item.get("data"))
                if kind == "run_error":
                    cancelled |= data.get("cancelled") is True
                    failure = failure or str(data.get("message") or "")
                    continue
                if kind == "run_issue" and data.get("phase") == "failed":
                    failure = str(data.get("description") or data.get("message") or "")
                yield Event(kind, data)
            if batch.get("done"):
                if not cancelled and (failure or batch.get("error")):
                    yield Event("run_error", {"message": failure or batch["error"]})
                yield Event("done", {"cancelled": cancelled})
                return
            pending = batch.get("pending")
            if isinstance(pending, dict) and pending.get("request_id") != answered:
                answered = pending.get("request_id")
                yield Event("interaction", pending)
            cursor = _cursor(batch)
            time.sleep(0.08 if pending is None else 0.25)

    def cancel(self, session_id: str, turn_id: str) -> None:
        self._call("cancel", session_id=session_id, turn_id=turn_id)

    def compact(self, session_id: str) -> None:
        self._call("compact", session_id=session_id)

    def steer(
        self, session_id: str, turn_id: str, text: str, *, images: list[Row] | None = None
    ) -> None:
        self._send("steer", session_id, text, images, turn_id=turn_id)

    def take(self, session_id: str, turn_id: str, ident: str) -> tuple[str, list[Row]]:
        row = self._call("take", session_id=session_id, turn_id=turn_id, id=ident)
        return _string(row, "text"), _rows(row.get("images", []))

    def queue(
        self, session_id: str, turn_id: str, ident: str, action: str, text: str | None = None
    ) -> None:
        self._call(
            "queue", session_id=session_id, turn_id=turn_id, id=ident, action=action, text=text
        )

    def respond(
        self, session_id: str, request_id: str, action: str, answer: str | None = None
    ) -> None:
        params: Row = {"session_id": session_id, "request_id": request_id, "action": action}
        if answer is not None:
            params["answer"] = answer
        self._call("respond", **params)
