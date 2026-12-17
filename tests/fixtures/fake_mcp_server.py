"""测试用的假 MCP stdio 服务器, 纯标准库.

从 stdin 按行读 JSON-RPC 2.0 消息, 在 stdout 逐行回响应. 提供 initialize,
tools/list, tools/call, 两个工具 normalize 与 explode. 未知方法回 -32601.

测试开关:
  --ignore <方法>     收到该方法后不回应, 用于验证客户端超时.
  --exit-after <方法> 收到该方法后写 stderr 并退出 7, 用于验证进程退出错误.
"""

from __future__ import annotations

import json
import sys
from typing import cast

TOOLS: list[dict[str, object]] = [
    {
        "name": "normalize",
        "title": "Normalize text",
        "description": "Normalize text by trimming surrounding whitespace.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to normalize"}},
            "required": ["text"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "explode",
        "title": "Explode",
        "description": "Always reports a tool error.",
        "inputSchema": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Why it exploded"}},
            "required": ["reason"],
        },
    },
]


def _result(value: object) -> dict[str, object]:
    return {"result": value}


def _error_payload(code: int, message: str) -> dict[str, object]:
    return {"error": {"code": code, "message": message}}


def _initialize(params: object) -> dict[str, object]:
    data = cast(dict[str, object], params) if isinstance(params, dict) else {}
    version = data.get("protocolVersion")
    if not isinstance(version, str):
        version = "2025-11-25"
    return _result(
        {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "1.2.3"},
        }
    )


def _call_tool(params: object) -> dict[str, object]:
    data = cast(dict[str, object], params) if isinstance(params, dict) else {}
    name = data.get("name")
    raw_arguments = data.get("arguments")
    arguments = cast(dict[str, object], raw_arguments) if isinstance(raw_arguments, dict) else {}
    if name == "normalize":
        text = arguments.get("text")
        if not isinstance(text, str):
            return _error_payload(-32602, "Invalid params: text must be a string")
        return _result({"content": [{"type": "text", "text": f"normalized: {text.strip()}"}]})
    if name == "explode":
        reason = arguments.get("reason")
        text = reason if isinstance(reason, str) else "boom"
        return _result(
            {
                "content": [{"type": "text", "text": f"exploded: {text}"}],
                "isError": True,
            }
        )
    return _error_payload(-32601, f"Unknown tool: {name}")


def _dispatch(method: str, params: object) -> dict[str, object]:
    if method == "initialize":
        return _initialize(params)
    if method == "tools/list":
        return _result({"tools": TOOLS})
    if method == "tools/call":
        return _call_tool(params)
    return _error_payload(-32601, f"Method not found: {method}")


def _write(payload: dict[str, object]) -> None:
    data = json.dumps(payload, ensure_ascii=False)
    sys.stdout.buffer.write(data.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def _response(request_id: object, payload: dict[str, object]) -> dict[str, object]:
    response: dict[str, object] = {"jsonrpc": "2.0", "id": request_id}
    response.update(payload)
    return response


def serve(ignore: str, exit_after: str) -> int:
    for raw in sys.stdin.buffer:
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            _write(_response(None, _error_payload(-32700, "Parse error")))
            continue
        if not isinstance(parsed, dict):
            _write(_response(None, _error_payload(-32600, "Invalid Request")))
            continue
        message = cast(dict[str, object], parsed)
        request_id = message.get("id")
        if request_id is None:
            # 通知不带 id, 不回应.
            continue
        method = message.get("method")
        if not isinstance(method, str):
            _write(_response(request_id, _error_payload(-32600, "Invalid Request")))
            continue
        if method == ignore:
            continue
        if method == exit_after:
            print(f"fake mcp server: exiting after {method}", file=sys.stderr, flush=True)
            return 7
        _write(_response(request_id, _dispatch(method, message.get("params"))))
    return 0


def _flag(arguments: list[str], name: str) -> str:
    if name not in arguments:
        return ""
    index = arguments.index(name)
    if index + 1 >= len(arguments):
        return ""
    return arguments[index + 1]


def main() -> int:
    arguments = sys.argv[1:]
    return serve(_flag(arguments, "--ignore"), _flag(arguments, "--exit-after"))


if __name__ == "__main__":
    raise SystemExit(main())
