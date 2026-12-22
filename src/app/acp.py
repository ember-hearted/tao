"""Agent Client Protocol v1 over newline-delimited JSON-RPC on stdio."""

from __future__ import annotations

import json
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from queue import Queue
from threading import Thread
from typing import BinaryIO

from ai.message import JsonObject, JsonValue

from .client import Client, ClientError, Event, Turn

type RequestId = int | str
type Inbox = Queue[bytes | Event | ClientError | None]


@dataclass(slots=True)
class _Prompt:
    request_id: RequestId
    turn: Turn
    tool_id: str = ""
    permission: str | None = None
    cancelling: bool = False


def _text(value: JsonValue) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("需要非空文本")
    return value


def _prompt(blocks: JsonValue) -> str:
    if not isinstance(blocks, list):
        raise ValueError("prompt 需要文本块数组")
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            raise ValueError("仅支持 text 类型的内容块")
        text = block.get("text")
        if not isinstance(text, str):
            raise ValueError("text 需要字符串")
        parts.append(text)
    return _text("".join(parts))


def _read(source: BinaryIO, inbox: Inbox) -> None:
    try:
        for line in source:
            if line.strip():
                inbox.put(line)
    finally:
        inbox.put(None)


def _events(client: Client, turn: Turn, inbox: Inbox) -> None:
    try:
        for event in client.events(turn):
            inbox.put(event)
            if event.type in ("done", "run_error"):
                return
        inbox.put(ClientError("轮次事件流意外结束"))
    except ClientError as error:
        inbox.put(error)


class _Connection:
    def __init__(self, client: Client, output: BinaryIO) -> None:
        self.client = client
        self.output = output
        self.initialized = False
        self.session: str | None = None
        self.prompt: _Prompt | None = None
        self.inbox: Inbox = Queue(maxsize=256)

    def run(self, source: BinaryIO) -> None:
        Thread(target=_read, args=(source, self.inbox), daemon=True).start()
        while (item := self.inbox.get()) is not None:
            if isinstance(item, bytes):
                self._receive(item)
            elif self.prompt:
                if isinstance(item, ClientError):
                    self._error(self.prompt.request_id, -32000, str(item))
                    self.prompt = None
                else:
                    self._event(self.prompt, item)

    def _send(self, **fields: JsonValue) -> None:
        line = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False)
        self.output.write(line.encode("utf-8", "backslashreplace") + b"\n")
        self.output.flush()

    def _error(self, ident: RequestId | None, code: int, message: str) -> None:
        self._send(id=ident, error={"code": code, "message": message})

    def _receive(self, line: bytes) -> None:
        try:
            msg: JsonValue = json.loads(line.decode())
        except (ValueError, RecursionError):
            self._error(None, -32700, "Parse error")
            return
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self._error(None, -32600, "Invalid Request")
            return
        if "method" not in msg and ("result" in msg or "error" in msg):
            self._permission_reply(msg)
            return
        method = msg.get("method")
        ident = msg.get("id")
        if not isinstance(method, str):
            self._error(None, -32600, "Invalid Request")
            return
        params = msg.get("params", {})
        if "id" not in msg:
            if method == "session/cancel" and isinstance(params, dict) and self.prompt:
                turn = self.prompt.turn
                if params.get("sessionId") == turn.session_id and not self.prompt.cancelling:
                    try:
                        self.client.cancel(turn.session_id, turn.turn_id)
                    except ClientError as error:
                        self._chunk("agent_message_chunk", f"中止未提交。{error}")
                    else:
                        self.prompt.cancelling = True
                        self.prompt.permission = None
            return
        if not isinstance(ident, (str, int)) or isinstance(ident, bool):
            self._error(None, -32600, "Invalid Request")
            return
        if not isinstance(params, dict):
            self._error(ident, -32602, "Invalid params")
            return
        try:
            self._request(ident, method, params)
        except (ValueError, OSError) as error:
            self._error(ident, -32602, str(error))
        except ClientError as error:
            self._error(ident, -32000, str(error))

    def _request(self, ident: RequestId, method: str, params: JsonObject) -> None:
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise ValueError("需要 protocolVersion 1")
            self.initialized = True
            self._send(
                id=ident,
                result={
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "sessionCapabilities": {"list": {}},
                        "promptCapabilities": {
                            "image": False,
                            "audio": False,
                            "embeddedContext": False,
                        },
                    },
                    "authMethods": [],
                },
            )
        elif not self.initialized:
            self._error(ident, -32002, "请先 initialize")
        elif method == "session/list":
            cwd = self.client.snapshot().cwd
            rows: list[JsonValue] = []
            if (
                params.get("cwd") is None
                or Path(_text(params["cwd"])).resolve() == Path(cwd).resolve()
            ):
                for row in self.client.sessions():
                    rows.append({"sessionId": row["id"], "cwd": cwd, "title": row.get("title")})
            self._send(id=ident, result={"sessions": rows})
        elif method in ("session/new", "session/load"):
            if self.prompt:
                raise ClientError("请先结束当前轮次")
            cwd = Path(_text(params.get("cwd")))
            if not cwd.is_absolute() or cwd.resolve() != Path(self.client.snapshot().cwd).resolve():
                raise ValueError("cwd 必须是服务端当前工作区的绝对路径")
            if params.get("mcpServers", []) != []:
                raise ValueError("请在 tao 服务端配置 MCP")
            if method == "session/new":
                self.session = self.client.new().session_id
                self._send(id=ident, result={"sessionId": self.session})
            else:
                snapshot = self.client.load(_text(params.get("sessionId")))
                self.session = snapshot.session_id
                for row in snapshot.messages:
                    self._replay(row)
                self._send(id=ident, result={})
        elif method == "session/prompt":
            if self.prompt:
                raise ClientError("已有运行中的轮次")
            if not self.session or params.get("sessionId") != self.session:
                raise ValueError("请先创建或加载对应会话")
            turn = self.client.start(self.session, _prompt(params.get("prompt")))
            self.prompt = _Prompt(ident, turn)
            Thread(target=_events, args=(self.client, turn, self.inbox), daemon=True).start()
        else:
            self._error(ident, -32601, "Method not found")

    def _update(self, change: str, **values: JsonValue) -> None:
        self._send(
            method="session/update",
            params={"sessionId": self.session, "update": {"sessionUpdate": change, **values}},
        )

    def _chunk(self, kind: str, text: JsonValue) -> None:
        if isinstance(text, str) and text:
            self._update(kind, content={"type": "text", "text": text})

    def _tool(self, call: JsonObject) -> None:
        self._update(
            "tool_call",
            toolCallId=call["id"],
            title=call["name"],
            rawInput=call.get("args", call.get("arguments")),
            status="in_progress",
            kind="other",
        )

    def _result(self, data: JsonObject) -> None:
        text = data.get("text") or ""
        self._update(
            "tool_call_update",
            toolCallId=data.get("id", data.get("tool_call_id")),
            status="failed"
            if data.get("is_error") or data.get("status") == "error"
            else "completed",
            content=[{"type": "content", "content": {"type": "text", "text": text}}],
        )

    def _replay(self, row: JsonObject) -> None:
        if row.get("role") == "user":
            self._chunk("user_message_chunk", row.get("text"))
        elif row.get("role") == "assistant":
            self._chunk("agent_message_chunk", row.get("text"))
            calls = row.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, dict):
                        self._tool(call)
        elif row.get("role") == "tool":
            self._result(row)

    def _event(self, prompt: _Prompt, event: Event) -> None:
        data = event.data
        if event.type == "message_update":
            self._chunk("agent_message_chunk", data.get("delta"))
        elif event.type == "tool_start":
            prompt.tool_id = str(data["id"])
            self._tool(data)
        elif event.type == "tool_end":
            if prompt.tool_id == data.get("id"):
                prompt.permission = None
            self._result(data)
        elif event.type == "interaction" and not prompt.cancelling:
            if data.get("kind") == "approval":
                prompt.permission = str(data["request_id"])
                self._send(
                    id="approval:" + prompt.permission,
                    method="session/request_permission",
                    params={
                        "sessionId": self.session,
                        "toolCall": {
                            "toolCallId": prompt.tool_id or prompt.permission,
                            "title": data["tool"],
                            "rawInput": data.get("arguments"),
                        },
                        "options": [
                            {"optionId": "allow_once", "name": "仅本次允许", "kind": "allow_once"},
                            {"optionId": "reject_once", "name": "拒绝", "kind": "reject_once"},
                        ],
                    },
                )
            else:
                self._chunk(
                    "agent_message_chunk", f"请在 Web 或 TUI 中回答问题。{data.get('question', '')}"
                )
        elif event.type == "run_error":
            self._error(prompt.request_id, -32000, str(data.get("message", "运行失败")))
            self.prompt = None
        elif event.type == "done":
            self._send(
                id=prompt.request_id,
                result={"stopReason": "cancelled" if data.get("cancelled") else "end_turn"},
            )
            self.prompt = None

    def _permission_reply(self, msg: JsonObject) -> None:
        prompt = self.prompt
        if not prompt or not prompt.permission or msg.get("id") != "approval:" + prompt.permission:
            return
        request_id = prompt.permission
        prompt.permission = None
        result = msg.get("result")
        outcome = result.get("outcome") if isinstance(result, dict) else None
        allow = (
            "error" not in msg
            and isinstance(outcome, dict)
            and outcome.get("outcome") == "selected"
            and outcome.get("optionId") == "allow_once"
        )
        try:
            self.client.respond(
                prompt.turn.session_id, request_id, "allow_once" if allow else "deny"
            )
        except ClientError as error:
            self._chunk("agent_message_chunk", f"审批未提交。{error}")


def run_acp(
    client: Client, *, source: BinaryIO | None = None, output: BinaryIO | None = None
) -> int:
    with suppress(BrokenPipeError, KeyboardInterrupt):
        _Connection(client, output or sys.stdout.buffer).run(source or sys.stdin.buffer)
    return 0
