"""MCP stdio 客户端与工具适配.

线格式: stdin/stdout 上每行一条 JSON-RPC 2.0 消息, 请求带递增整数 id.
本期覆盖: initialize 握手, tools/list (跟随 nextCursor 分页), tools/call.
本期不做: resources, prompts, sampling, 服务器通知处理, HTTP 传输.

错误策略: 统一抛 McpError. 请求等不到响应时按超时报错, 服务器进程退出时
报错并附 stderr 末尾, 这样开发期能直接看到服务器自己的诊断.

行为参考 pi 的 packages/mcp/src/{client,transports/stdio,transports/lines}.ts:
按 id 派发响应, 只做 initialize 与工具调用, stdio 关闭后让服务器自行退出.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from ai.message import ImageContent, JsonValue, TextContent, ToolResultContent
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)

# 握手默认请求的协议版本. 服务器可以回自己的版本, 我们原样接受, 不做版本协商.
LATEST_PROTOCOL_VERSION = "2025-11-25"
# tools/list 的分页上限, 防止服务器返回永远前进的游标.
MAX_LIST_PAGES = 100


class McpError(Exception):
    """MCP 协议或连接错误. JSON-RPC 错误保留 code 与 data."""

    def __init__(self, message: str, *, code: int | None = None, data: JsonValue = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


@dataclass(frozen=True, slots=True, kw_only=True)
class ClientInfo:
    """initialize 里报给服务器的客户端身份."""

    name: str
    version: str
    title: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerInfo:
    """服务器在 initialize 结果里报的身份."""

    name: str
    version: str
    title: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class InitializeResult:
    """握手的完整结果. 协议版本原样保留, 不做版本协商."""

    protocol_version: str
    capabilities: dict[str, JsonValue]
    server_info: ServerInfo
    instructions: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpec:
    """tools/list 的一个条目, 字段名按我们的 snake_case."""

    name: str
    input_schema: dict[str, JsonValue]
    description: str | None = None
    title: str | None = None
    output_schema: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CallToolResult:
    """tools/call 的原始内容块. 这是线格式, 交给 McpTool 再翻译."""

    content: list[dict[str, JsonValue]]
    is_error: bool = False
    structured_content: JsonValue = None


class McpSession:
    """跨传输共享工具、资源和提示的协议解析."""

    @property
    def server_info(self) -> ServerInfo | None:
        raise NotImplementedError

    def request(self, method: str, params: dict[str, JsonValue] | None = None) -> JsonValue:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def _list(self, method: str, key: str) -> list[JsonValue]:
        items: list[JsonValue] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_LIST_PAGES):
            params: dict[str, JsonValue] | None = None if cursor is None else {"cursor": cursor}
            page = _expect_object(self.request(method, params), method)
            values = page.get(key)
            if not isinstance(values, list):
                raise McpError(f"{method} 结果的 {key} 应为列表")
            items.extend(values)
            cursor_value = page.get("nextCursor")
            if cursor_value is None or cursor_value == "":
                return items
            if not isinstance(cursor_value, str):
                raise McpError(f"{method} 的 nextCursor 应为字符串")
            if cursor_value in seen:
                raise McpError(f"{method} 返回了重复游标: {cursor_value}")
            cursor = cursor_value
            seen.add(cursor)
        raise McpError(f"{method} 超过 {MAX_LIST_PAGES} 页")

    def list_resources(self) -> list[JsonValue]:
        return self._list("resources/list", "resources")

    def list_resource_templates(self) -> list[JsonValue]:
        return self._list("resources/templates/list", "resourceTemplates")

    def read_resource(self, uri: str) -> JsonValue:
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[JsonValue]:
        return self._list("prompts/list", "prompts")

    def get_prompt(self, name: str, arguments: dict[str, str] | None = None) -> JsonValue:
        return self.request("prompts/get", {"name": name, "arguments": dict(arguments or {})})

    def list_tools(self) -> list[ToolSpec]:
        return [_decode_tool(item) for item in self._list("tools/list", "tools")]

    def call_tool(
        self,
        name: str,
        arguments: dict[str, JsonValue] | None = None,
    ) -> CallToolResult:
        """调用服务器上的一个工具, 返回原始内容块与错误标记."""
        params: dict[str, JsonValue] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        data = _expect_object(self.request("tools/call", params), "tools/call 结果")
        raw_content = data.get("content")
        content: list[dict[str, JsonValue]] = []
        if raw_content is not None:
            if not isinstance(raw_content, list):
                raise McpError(f"MCP 工具 {name} 的 content 应为列表")
            for block in raw_content:
                content.append(_expect_object(block, f"MCP 工具 {name} 的内容块"))
        raw_error = data.get("isError")
        if raw_error is None:
            is_error = False
        elif isinstance(raw_error, bool):
            is_error = raw_error
        else:
            raise McpError(f"MCP 工具 {name} 的 isError 应为布尔值")
        return CallToolResult(
            content=content,
            is_error=is_error,
            structured_content=data.get("structuredContent"),
        )


class McpClient(McpSession):
    """一个 stdio MCP 服务器进程的客户端.

    构造时启动进程; initialize / list_tools / call_tool 按需发请求.
    所有请求共用一条 stdin/stdout 管道, 由读线程按 id 派发响应.
    """

    def __init__(
        self,
        command: str,
        args: Sequence[str] = (),
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        request_timeout: float = 10.0,
        connect_timeout: float | None = None,
        close_timeout: float = 2.0,
        max_stderr_bytes: int = 64 * 1024,
    ) -> None:
        self._request_timeout = request_timeout
        # 握手允许比普通请求更长, 服务器冷启动可能慢.
        self._connect_timeout = request_timeout if connect_timeout is None else connect_timeout
        self._close_timeout = close_timeout
        self._max_stderr_bytes = max_stderr_bytes
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._pending_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._closed = False
        self._closed_reason = ""
        self._server_info: ServerInfo | None = None
        self._protocol_version: str | None = None
        self._instructions: str | None = None
        environment = os.environ.copy()
        if env is not None:
            environment.update(env)
        try:
            process = subprocess.Popen(
                [command, *args],
                cwd=cwd,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as error:
            raise McpError(f"无法启动 MCP 服务器 {command}: {error}") from error
        self._process: subprocess.Popen[bytes] = process
        self._stdout_reader = threading.Thread(
            target=self._read_stdout,
            name="mcp-stdout",
            daemon=True,
        )
        self._stderr_reader = threading.Thread(
            target=self._read_stderr,
            name="mcp-stderr",
            daemon=True,
        )
        self._stdout_reader.start()
        self._stderr_reader.start()

    @property
    def pid(self) -> int | None:
        """服务器进程号."""
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        """服务器退出码; 还活着时为 None."""
        return self._process.poll()

    @property
    def server_info(self) -> ServerInfo | None:
        """initialize 之后服务器报的身份."""
        return self._server_info

    @property
    def protocol_version(self) -> str | None:
        """initialize 之后选用的协议版本."""
        return self._protocol_version

    @property
    def instructions(self) -> str | None:
        """initialize 结果里服务器给的说明."""
        return self._instructions

    def initialize(
        self,
        *,
        protocol_version: str = LATEST_PROTOCOL_VERSION,
        client_info: ClientInfo,
    ) -> InitializeResult:
        """发 initialize 握手, 成功后补发 notifications/initialized."""
        raw_info: dict[str, JsonValue] = {
            "name": client_info.name,
            "version": client_info.version,
        }
        if client_info.title is not None:
            raw_info["title"] = client_info.title
        params: dict[str, JsonValue] = {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": raw_info,
        }
        data = _expect_object(
            self._request("initialize", params, self._connect_timeout),
            "initialize 结果",
        )
        version = _expect_str(data, "protocolVersion", "initialize 结果")
        capabilities = _expect_object_value(data, "capabilities", "initialize 结果")
        info = _expect_object_value(data, "serverInfo", "initialize 结果")
        server = ServerInfo(
            name=_expect_str(info, "name", "initialize 结果的 serverInfo"),
            version=_expect_str(info, "version", "initialize 结果的 serverInfo"),
            title=_optional_str(info, "title", "initialize 结果的 serverInfo"),
        )
        instructions = _optional_str(data, "instructions", "initialize 结果")
        self._protocol_version = version
        self._server_info = server
        self._instructions = instructions
        self._notify("notifications/initialized", None)
        return InitializeResult(
            protocol_version=version,
            capabilities=capabilities,
            server_info=server,
            instructions=instructions,
        )

    def request(self, method: str, params: dict[str, JsonValue] | None = None) -> JsonValue:
        """发一个请求并等对应 id 的响应. 超时或连接断开抛 McpError."""
        return self._request(method, params, self._request_timeout)

    def _request(
        self,
        method: str,
        params: dict[str, JsonValue] | None,
        timeout: float,
    ) -> JsonValue:
        pending = _Pending()
        with self._pending_lock:
            if self._closed:
                raise McpError(self._closed_message())
            request_id = self._next_id
            self._next_id += 1
            self._pending[request_id] = pending
        message: dict[str, JsonValue] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        try:
            self._send(message)
        except McpError:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise
        settled = pending.done.wait(timeout)
        with self._pending_lock:
            self._pending.pop(request_id, None)
        if not settled:
            raise McpError(f"MCP 请求 {method} 超时, 超过 {timeout:g} 秒")
        if pending.error is not None:
            raise pending.error
        return pending.result

    def close(self) -> None:
        """关 stdin 让服务器自行退出; 超时后 terminate, 再超时 kill. 幂等."""
        process = self._process
        if self._closed and process.poll() is not None:
            return
        self._mark_closed("MCP 客户端已关闭")
        stdin = process.stdin
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()
        try:
            process.wait(timeout=self._close_timeout)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=self._close_timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=self._close_timeout)
        self._stdout_reader.join(timeout=self._close_timeout)
        self._stderr_reader.join(timeout=self._close_timeout)
        for stream in (process.stdout, process.stderr):
            if stream is None:
                continue
            with contextlib.suppress(OSError, ValueError):
                stream.close()

    def _notify(self, method: str, params: dict[str, JsonValue] | None) -> None:
        message: dict[str, JsonValue] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def _send(self, message: dict[str, JsonValue]) -> None:
        if self._closed or self._process.poll() is not None:
            self._mark_closed("MCP 服务器进程已退出")
            raise McpError(self._closed_message())
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        stdin = self._process.stdin
        if stdin is None:
            self._mark_closed("MCP 服务器没有 stdin 管道")
            raise McpError(self._closed_message())
        try:
            with self._write_lock:
                stdin.write(payload.encode("utf-8"))
                stdin.flush()
        except (OSError, ValueError) as error:
            self._mark_closed(f"写入 MCP 服务器失败: {error}")
            raise McpError(self._closed_message()) from error

    def _read_stdout(self) -> None:
        stdout = self._process.stdout
        if stdout is None:
            self._mark_closed("MCP 服务器没有 stdout 管道")
            return
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    parsed: object = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    self._dispatch(cast(dict[str, JsonValue], parsed))
        except (OSError, ValueError):
            pass
        # stdout 关闭通常意味着进程在退出; 给它一点时间收尾, 让 stderr 尾巴完整.
        self._stderr_reader.join(timeout=1.0)
        self._mark_closed("MCP 服务器关闭了 stdout")

    def _read_stderr(self) -> None:
        stderr = self._process.stderr
        if stderr is None:
            return
        try:
            while True:
                chunk = stderr.read(4096)
                if not chunk:
                    break
                self._append_stderr(chunk)
        except (OSError, ValueError):
            pass

    def _append_stderr(self, chunk: bytes) -> None:
        with self._stderr_lock:
            self._stderr.extend(chunk)
            overflow = len(self._stderr) - self._max_stderr_bytes
            if overflow > 0:
                del self._stderr[:overflow]

    def _dispatch(self, message: dict[str, JsonValue]) -> None:
        raw_id = message.get("id")
        if "method" in message:
            if raw_id is not None:
                reply: dict[str, JsonValue] = {"jsonrpc": "2.0", "id": raw_id}
                if message["method"] == "ping":
                    reply["result"] = {}
                else:
                    reply["error"] = {"code": -32601, "message": "Method not supported"}
                self._send(reply)
            return
        if isinstance(raw_id, bool):
            return
        if isinstance(raw_id, int):
            request_id = raw_id
        elif isinstance(raw_id, str) and raw_id.isdecimal():
            # 有的服务器把我们的整数 id 回成字符串; 与其它 MCP 客户端一样归一.
            request_id = int(raw_id)
        else:
            # 服务器发来的通知或请求; 本期不处理.
            return
        with self._pending_lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            # 超时后迟到的响应, 或未知 id.
            return
        error = message.get("error")
        if error is not None:
            pending.error = _decode_error(error)
        else:
            pending.result = message.get("result")
        pending.done.set()

    def _mark_closed(self, reason: str) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            tail = self._stderr_text()
            self._closed_reason = f"{reason}; 服务器 stderr 末尾:\n{tail}" if tail else reason
        with self._pending_lock:
            waiting = list(self._pending.values())
            self._pending.clear()
        for pending in waiting:
            pending.error = McpError(self._closed_reason)
            pending.done.set()

    def _closed_message(self) -> str:
        with self._state_lock:
            return self._closed_reason or "MCP 连接已关闭"

    def _stderr_text(self) -> str:
        with self._stderr_lock:
            data = bytes(self._stderr)
        return data.decode("utf-8", "replace").strip()


class _Pending:
    """一个在等的请求. 读线程填写结果并置事件, 等待方读事件."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: JsonValue = None
        self.error: McpError | None = None


class McpTool:
    """一个服务器工具在我们工具协议里的代理."""

    timeout_group = "mcp"
    timeout_seconds = 60.0

    def __init__(
        self,
        client: McpSession,
        server: str,
        spec: ToolSpec,
        *,
        name: str | None = None,
    ) -> None:
        self._client = client
        self._remote_name = spec.name
        self.server = server
        self.name = name if name is not None else spec.name
        self.label = spec.title if spec.title is not None else spec.name
        parameters, note = _parameter_schema(spec.input_schema)
        self.parameters = parameters
        self.description = _tool_description(spec, note)
        self.output_schema: JsonValue = spec.output_schema
        self.constrained_sampling: ConstrainedSampling | None = None
        # 远端调用不保证能并行, 统一走串行.
        self.read_only = False
        self.category: ToolCategory = "exec"
        self.execution_mode: Literal["sequential", "parallel"] = "sequential"
        self.prompt_snippet: str | None = f"调用 {server} 上的 MCP 工具 {spec.name}"
        self.prompt_guidelines: str | None = f"Call the MCP tool {spec.name} on server {server}."

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError(f"MCP 工具 {self.name} 的参数必须是对象")
        return cast(dict[str, JsonValue], args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            result = await asyncio.to_thread(
                self._client.call_tool,
                self._remote_name,
                params,
            )
        except McpError as error:
            return ToolResult(content=[TextContent(text=str(error))], is_error=True)
        return ToolResult(
            content=_content_blocks(result),
            is_error=result.is_error,
            structured_content=result.structured_content,
        )


class McpToolGroup:
    """一个 MCP 服务器的工具清单到我们工具映射的转换入口."""

    @classmethod
    def load(cls, client: McpSession, *, prefix: str | None = None) -> dict[str, Tool]:
        """拉 tools/list 并转成工具映射.

        给定非空 prefix 时, 每个工具名都是 `<prefix>.<远端名>`;
        未给时保留远端名, 只有同一服务器清单内重名才退到 `<服务器名>.<远端名>`.
        调用前应先 initialize, 否则服务器名回退为 mcp.
        """
        info = client.server_info
        server = info.name if info is not None else "mcp"
        tools: dict[str, Tool] = {}
        for spec in client.list_tools():
            if prefix:
                name = f"{prefix}.{spec.name}"
            elif spec.name not in tools:
                name = spec.name
            else:
                name = f"{server}.{spec.name}"
            if name in tools:
                raise McpError(f"MCP 工具名冲突: {name}")
            tools[name] = McpTool(client, server, spec, name=name)
        return tools


def _decode_tool(value: JsonValue) -> ToolSpec:
    data = _expect_object(value, "tools/list 条目")
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise McpError("tools/list 条目缺少 name")
    input_schema = data.get("inputSchema")
    if not isinstance(input_schema, dict):
        raise McpError(f"MCP 工具 {name} 的 inputSchema 应为对象")
    output_schema = data.get("outputSchema")
    return ToolSpec(
        name=name,
        input_schema=cast(dict[str, JsonValue], input_schema),
        description=_optional_str(data, "description", f"MCP 工具 {name}"),
        title=_optional_str(data, "title", f"MCP 工具 {name}"),
        output_schema=cast(dict[str, JsonValue], output_schema)
        if isinstance(output_schema, dict)
        else None,
    )


def _parameter_schema(schema: dict[str, JsonValue]) -> tuple[JsonSchemaObject, str]:
    """把服务器的 inputSchema 转成 JsonSchemaObject.

    对不上时返回空 properties 的 schema, 并给出一行说明; 说明会拼进工具 description.
    """
    empty = JsonSchemaObject(properties={})
    schema_type = schema.get("type")
    if schema_type is not None and schema_type != "object":
        return empty, _schema_note(schema)
    raw_properties = schema.get("properties")
    if raw_properties is None:
        properties: dict[str, JsonValue] = {}
    elif isinstance(raw_properties, dict):
        properties = cast(dict[str, JsonValue], raw_properties)
    else:
        return empty, _schema_note(schema)
    raw_required = schema.get("required")
    required: tuple[str, ...] = ()
    if raw_required is not None:
        if not isinstance(raw_required, list):
            return empty, _schema_note(schema)
        names: list[str] = []
        for item in raw_required:
            if not isinstance(item, str):
                return empty, _schema_note(schema)
            names.append(item)
        required = tuple(names)
    raw_additional = schema.get("additionalProperties")
    if raw_additional is not None and not isinstance(raw_additional, bool):
        return empty, _schema_note(schema)
    return (
        JsonSchemaObject(
            properties=properties,
            required=required,
            additional_properties=raw_additional is True,
        ),
        "",
    )


def _schema_note(schema: dict[str, JsonValue]) -> str:
    raw = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return f"\n参数 schema 无法完整映射, 原始 inputSchema: {raw}"


def _tool_description(spec: ToolSpec, note: str) -> str:
    if spec.description:
        text = spec.description.strip()
    elif spec.title:
        text = spec.title.strip()
    else:
        text = f"MCP tool {spec.name}"
    return f"{text}{note}"


def _content_blocks(result: CallToolResult) -> list[ToolResultContent]:
    """把 MCP 内容块翻成本地工具结果内容. 只映射文本, 其余给一行占位."""
    blocks: list[ToolResultContent] = []
    for block in result.content:
        raw_type = block.get("type")
        kind = raw_type if isinstance(raw_type, str) else "unknown"
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str):
                blocks.append(TextContent(text=text))
            else:
                blocks.append(TextContent(text="[MCP 文本块缺少 text]"))
            continue
        if kind == "image":
            data, mime = block.get("data"), block.get("mimeType")
            if isinstance(data, str) and isinstance(mime, str) and mime.startswith("image/"):
                blocks.append(ImageContent(data=data, mime_type=mime))
                continue
        if kind in ("resource", "resource_link"):
            blocks.append(TextContent(text=json.dumps(block, ensure_ascii=False)))
            continue
        blocks.append(TextContent(text=f"[MCP content {kind} omitted]"))
    if not blocks:
        if result.structured_content is not None:
            rendered = json.dumps(result.structured_content, ensure_ascii=False, indent=2)
            blocks.append(TextContent(text=rendered))
        else:
            blocks.append(TextContent(text="(no output)"))
    return blocks


def _decode_error(value: JsonValue) -> McpError:
    if not isinstance(value, dict):
        return McpError("服务器返回了无效的 JSON-RPC 错误对象")
    code = value.get("code")
    message = value.get("message")
    if isinstance(code, bool) or not isinstance(code, int) or not isinstance(message, str):
        return McpError("服务器返回了无效的 JSON-RPC 错误对象")
    return McpError(message, code=code, data=value.get("data"))


def _expect_object(value: JsonValue, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise McpError(f"{where} 应为对象")
    return cast(dict[str, JsonValue], value)


def _expect_object_value(data: dict[str, JsonValue], key: str, where: str) -> dict[str, JsonValue]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise McpError(f"{where} 的 {key} 应为对象")
    return cast(dict[str, JsonValue], value)


def _expect_str(data: dict[str, JsonValue], key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise McpError(f"{where} 的 {key} 应为字符串")
    return value


def _optional_str(data: dict[str, JsonValue], key: str, where: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise McpError(f"{where} 的 {key} 应为字符串")
    return value


__all__ = (
    "LATEST_PROTOCOL_VERSION",
    "CallToolResult",
    "ClientInfo",
    "InitializeResult",
    "McpClient",
    "McpError",
    "McpTool",
    "McpToolGroup",
    "ServerInfo",
    "ToolSpec",
)
