import asyncio
import json
from dataclasses import dataclass, field

import httpx

from .images import split_image
from .types import Chunk, Request, ToolCall, Usage


def translate(message, anthropic):
    m = message
    if m.role == "toolResult":
        if anthropic:
            return dict(
                role="user",
                content=[
                    dict(
                        type="tool_result",
                        tool_use_id=m.tool_call_id,
                        content=m.content,
                        is_error=m.is_error,
                    )
                ],
            )
        return dict(role="tool", tool_call_id=m.tool_call_id, content=m.content)
    row = dict(role=m.role, content=m.content)
    if m.role == "user" and m.images:
        row["content"] = [dict(type="text", text=m.content)] if m.content else []
        for uri in m.images:
            mime, data = split_image(uri)
            if anthropic:
                block = dict(
                    type="image", source=dict(type="base64", media_type=mime, data=data)
                )
            else:
                block = dict(type="image_url", image_url=dict(url=uri))
            row["content"].append(block)
    if m.calls:
        if anthropic:
            row["content"] = (
                [dict(type="text", text=m.content)] if m.content else []
            ) + [
                dict(type="tool_use", id=c.id, name=c.name, input=c.arguments)
                for c in m.calls
            ]
        else:
            row["tool_calls"] = [
                dict(
                    type="function",
                    id=c.id,
                    function=dict(name=c.name, arguments=json.dumps(c.arguments)),
                )
                for c in m.calls
            ]
    return row


def parse_calls(parts):
    calls = []
    for _, (cid, name, raw) in sorted(parts.items()):
        if not cid or not name:
            raise ValueError("incomplete tool call")
        try:
            args = json.loads(raw or "{}")
            if not isinstance(args, dict):
                raise ValueError
            calls.append(ToolCall(id=cid, name=name, arguments=args))
        except ValueError:
            calls.append(
                ToolCall(
                    id=cid, name=name, arguments={}, arguments_error="invalid arguments"
                )
            )
    return tuple(calls)


@dataclass
class Chat:
    base_url: str
    model: str
    key: str = field(default="", repr=False)
    anthropic: bool = False
    transport: httpx.AsyncBaseTransport | None = None
    retries: int = 2
    stream_usage: bool = True
    reasoning_field: str = "reasoning_content"

    def payload(self, r: Request):
        a = self.anthropic
        body = dict(
            model=self.model,
            stream=True,
            max_tokens=r.max_tokens,
            messages=[
                translate(m, a) for m in r.messages if not (a and m.role == "system")
            ],
        )
        if r.temperature is not None:
            body["temperature"] = r.temperature
        if a:
            body["system"] = "\n".join(
                m.content for m in r.messages if m.role == "system"
            )
            if r.tools:
                body["tools"] = [
                    dict(
                        name=t["name"],
                        description=t["description"],
                        input_schema=t["parameters"],
                    )
                    for t in r.tools
                ]
        else:
            if r.tools:
                body["tools"] = [dict(type="function", function=t) for t in r.tools]
            if self.stream_usage:
                body["stream_options"] = dict(include_usage=True)
            if r.thinking_level:
                body["reasoning_effort"] = r.thinking_level
        return body

    async def __call__(self, r):
        key = r.api_key or self.key
        headers = (
            {"x-api-key": key, "anthropic-version": "2023-06-01"}
            if self.anthropic
            else ({"Authorization": "Bearer " + key} if key else {})
        )
        url = self.base_url.rstrip("/") + (
            "/messages" if self.anthropic else "/chat/completions"
        )
        async with httpx.AsyncClient(transport=self.transport, timeout=90) as client:
            for attempt in range(self.retries + 1):
                async with client.stream(
                    "POST", url, headers=headers, json=self.payload(r)
                ) as resp:
                    if resp.status_code in (429, 502, 503) and attempt < self.retries:
                        await asyncio.sleep(0.2 * 2**attempt)
                        continue
                    resp.raise_for_status()
                    async for chunk in self.decode(resp.aiter_lines()):
                        yield chunk
                    return

    async def decode(self, lines):
        parts = {}
        usage = {}
        finish = ""
        async for line in lines:
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            if not data:
                continue
            obj = json.loads(data)
            if "error" in obj:
                raise RuntimeError("upstream stream error")
            usage.update(obj.get("usage") or {})
            if self.anthropic:
                kind = obj["type"]
                if kind == "message_start":
                    usage.update(obj["message"]["usage"])
                if kind == "message_stop":
                    break
                index = obj.get("index", 0)
                b = obj.get("content_block", {})
                if b.get("type") == "tool_use":
                    parts[index] = [b["id"], b["name"], ""]
                d = obj.get("delta", {})
                if "partial_json" in d:
                    parts[index][2] += d["partial_json"]
                finish = d.get("stop_reason") or finish
                text, thinking = d.get("text"), d.get("thinking")
            else:
                if not obj.get("choices"):
                    continue
                choice = obj["choices"][0]
                finish = choice.get("finish_reason") or finish
                d = choice.get("delta", {})
                text, thinking = d.get("content"), d.get(self.reasoning_field)
                for tc in d.get("tool_calls") or []:
                    part = parts.setdefault(tc["index"], ["", "", ""])
                    fn = tc.get("function") or {}
                    part[0] += tc.get("id") or ""
                    part[1] += fn.get("name") or ""
                    part[2] += fn.get("arguments") or ""
            if text:
                yield Chunk(text=text)
            if thinking:
                yield Chunk(thinking=thinking)
        if not finish:
            raise RuntimeError("truncated stream")
        u = usage
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        yield Chunk(
            calls=parse_calls(parts),
            finish=finish,
            usage=Usage(
                input=u.get("input_tokens", u.get("prompt_tokens", 0) - cached),
                output=u.get("output_tokens", u.get("completion_tokens", 0)),
                cache_read=u.get("cache_read_input_tokens", cached),
                cache_write=u.get("cache_creation_input_tokens", 0),
                reasoning=(u.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens", 0
                ),
            ),
        )
