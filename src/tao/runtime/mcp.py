"""Minimal serialized stdio MCP client for trusted local executables."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from functools import partial

from ..ai.types import Tool


class Client:
    def __init__(self, process, timeout):
        self.process = process
        self.timeout = timeout
        self.seq = 0
        self.lock = asyncio.Lock()

    async def rpc(self, method, params, notify=False):
        async with self.lock, asyncio.timeout(self.timeout):
            self.seq += 1
            body = dict(jsonrpc="2.0", method=method, params=params)
            if not notify:
                body["id"] = self.seq
            self.process.stdin.write(json.dumps(body).encode() + b"\n")
            await self.process.stdin.drain()
            if notify:
                return
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    raise ConnectionError("MCP server closed")
                obj = json.loads(line)
                if obj.get("id") != self.seq or "method" in obj:
                    continue
                if "error" in obj:
                    raise RuntimeError("MCP request failed")
                return obj["result"]

    async def execute(self, name, args, update):
        result = await self.rpc("tools/call", dict(name=name, arguments=args))
        if result.get("isError"):
            raise RuntimeError("MCP tool failed")
        return result.get("structuredContent", result.get("content"))

    async def tools(self, allow):
        result = []
        seen = set()
        params = {}
        while True:
            page = await self.rpc("tools/list", params)
            for spec in page["tools"]:
                name = spec["name"]
                if name in allow:
                    result.append(
                        Tool(
                            name=name,
                            description=spec.get("description", name),
                            parameters=spec["inputSchema"],
                            read_only=allow[name] is True,
                            execute=partial(self.execute, name),
                            sequential=True,
                        )
                    )
            cursor = page.get("nextCursor")
            if not cursor:
                return result
            if cursor in seen:
                raise ValueError("repeated cursor")
            seen.add(cursor)
            params = {"cursor": cursor}


@asynccontextmanager
async def connect(*argv, request_timeout=30):
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env={"PATH": os.defpath},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=2**20,
    )
    try:
        client = Client(proc, request_timeout)
        version = "2025-06-18"
        info = await client.rpc(
            "initialize",
            dict(
                protocolVersion=version,
                capabilities={},
                clientInfo=dict(name="tao", version="0.1.0"),
            ),
        )
        if info.get("protocolVersion") != version:
            raise ValueError("unsupported MCP version")
        await client.rpc("notifications/initialized", {}, True)
        yield client
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 1)
        except TimeoutError:
            proc.kill()
            await proc.wait()
