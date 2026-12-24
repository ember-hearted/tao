"""IM 的四个模型工具: im_history / im_read / im_send / im_reply."""

from __future__ import annotations

import json
from typing import Literal

from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)

from .model import ImError, ImMessage
from .service import ImService


def _dump(payload: dict[str, JsonValue]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(error: ImError | ValueError) -> ToolResult:
    if isinstance(error, ImError):
        payload: dict[str, JsonValue] = {"ok": False, "code": error.code, "message": error.message}
    else:
        payload = {"ok": False, "code": "invalid_input", "message": str(error)}
    return make_result(_dump(payload), is_error=True)


def _message_payload(message: ImMessage) -> dict[str, JsonValue]:
    return message.to_payload()


class _ImTool:
    name: str
    label: str = "IM"
    description: str
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    parameters: JsonSchemaObject

    def __init__(self, service: ImService) -> None:
        self._service = service

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("参数必须是对象")
        return args

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        raise NotImplementedError


class ImHistoryTool(_ImTool):
    name: str = "im_history"
    description: str = (
        "Read one page of an IM chat's history, paging by seq with before or after."
    )
    prompt_snippet: str | None = "im_history: read IM history"
    prompt_guidelines: str | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "chat": {
                "type": "string",
                "description": "Chat id; omit to use the default chat",
            },
            "before": {"type": "integer"},
            "after": {"type": "integer"},
            "limit": {"type": "integer"},
        }
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        chat = params.get("chat")
        before = params.get("before")
        after = params.get("after")
        limit = params.get("limit", 50)
        try:
            if chat is not None and not isinstance(chat, str):
                raise ValueError("chat 必须是字符串")
            if before is not None and (not isinstance(before, int) or isinstance(before, bool)):
                raise ValueError("before 必须是整数")
            if after is not None and (not isinstance(after, int) or isinstance(after, bool)):
                raise ValueError("after 必须是整数")
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise ValueError("limit 必须是整数")
            messages = self._service.history(
                chat,
                before=before,
                after=after,
                limit=limit,
            )
        except (ImError, ValueError) as error:
            return _error(error)
        payload: dict[str, JsonValue] = {
            "ok": True,
            "chat": chat if chat is not None else self._service.home_chat,
            "messages": [_message_payload(message) for message in messages],
        }
        return make_result(_dump(payload))


class ImReadTool(_ImTool):
    name: str = "im_read"
    description: str = (
        "Read one IM message by id, including sender, time, text, and reply relationship."
    )
    prompt_snippet: str | None = "im_read: read an IM message"
    prompt_guidelines: str | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={"id": {"type": "string"}, "chat": {"type": "string"}},
        required=("id",),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        message_id = params.get("id")
        chat = params.get("chat")
        try:
            if not isinstance(message_id, str):
                raise ValueError("id 必须是字符串")
            if chat is not None and not isinstance(chat, str):
                raise ValueError("chat 必须是字符串")
            message = self._service.read(message_id, chat)
        except (ImError, ValueError) as error:
            return _error(error)
        return make_result(_dump({"ok": True, "message": _message_payload(message)}))


class ImSendTool(_ImTool):
    name: str = "im_send"
    description: str = (
        "Explicitly post markdown text to an IM chat; assistant output is private by "
        "default and is not sent automatically."
    )
    prompt_snippet: str | None = "im_send: send a message to an IM chat"
    prompt_guidelines: str | None = (
        "To reply to a message received in IM, send explicitly with im_send or im_reply; "
        "incoming IM messages include a chat id, so pass the same chat when sending."
    )
    read_only: bool = False
    category: ToolCategory = "exec"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "chat": {
                "type": "string",
                "description": "Chat id; omit to use the default chat",
            },
            "text": {"type": "string", "description": "Markdown text to send"},
        },
        required=("text",),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        chat = params.get("chat")
        text = params.get("text")
        try:
            if not isinstance(text, str) or not text.strip():
                raise ValueError("text 必须是非空字符串")
            if chat is not None and not isinstance(chat, str):
                raise ValueError("chat 必须是字符串")
            receipt = await self._service.send(chat, text)
        except (ImError, ValueError) as error:
            return _error(error)
        return make_result(_dump({"ok": True, "receipt": receipt.to_payload()}))


class ImReplyTool(_ImTool):
    name: str = "im_reply"
    description: str = (
        "Explicitly reply to an IM message; quote the original message id and post "
        "markdown text."
    )
    prompt_snippet: str | None = "im_reply: reply to an IM message"
    prompt_guidelines: str | None = None
    read_only: bool = False
    category: ToolCategory = "exec"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "chat": {"type": "string"},
            "message_id": {"type": "string"},
            "text": {"type": "string"},
        },
        required=("message_id", "text"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        chat = params.get("chat")
        message_id = params.get("message_id")
        text = params.get("text")
        try:
            if not isinstance(message_id, str) or not isinstance(text, str) or not text.strip():
                raise ValueError("message_id 与 text 必须是非空字符串")
            if chat is not None and not isinstance(chat, str):
                raise ValueError("chat 必须是字符串")
            receipt = await self._service.send(chat, text, reply_to=message_id)
        except (ImError, ValueError) as error:
            return _error(error)
        return make_result(_dump({"ok": True, "receipt": receipt.to_payload()}))


__all__ = ("ImHistoryTool", "ImReadTool", "ImReplyTool", "ImSendTool")
