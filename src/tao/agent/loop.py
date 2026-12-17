import asyncio
import inspect
import json
import time
from collections import defaultdict, deque
from dataclasses import asdict, replace
from uuid import uuid4

import jsonschema

from ..ai.types import Message, Request

HOOKS = {
    "to_llm",
    "transform_context",
    "prepare_request",
    "prepare_next_turn",
    "finish_turn",
    "before_tool_call",
    "after_tool_call",
}


class Agent:
    def __init__(
        self,
        provider,
        store,
        session=None,
        *,
        prompt="",
        tools=(),
        authorize=None,
        window=0,
        max_tokens=2048,
        summarize=None,
        parallel=8,
        thinking_level=None,
    ):
        self.provider, self.store, self.session = (
            provider,
            store,
            session or uuid4().hex,
        )
        self.prompt, self.window, self.max_tokens, self.summarize = (
            prompt,
            window,
            max_tokens,
            summarize,
        )
        self.thinking_level = thinking_level
        self.tools = {}
        self.authorize = authorize
        self.parallel = max(1, min(parallel, 8))
        self.hooks = defaultdict(list)
        self.steering, self.followups = deque(), deque()
        self.task = None
        for tool in tools:
            self.register(tool)

    def set_session_id(self, session_id: str):
        if self.task:
            raise RuntimeError("cannot switch an active session")
        if not session_id.strip():
            raise ValueError("empty session id")
        if session_id != self.session:
            self.steering.clear()
            self.followups.clear()
            self.session = session_id

    def register(self, tool):
        if tool.name in self.tools:
            raise ValueError(tool.name)
        jsonschema.Draft202012Validator.check_schema(tool.parameters)
        self.tools[tool.name] = tool

    def on(self, name, callback):
        if name not in HOOKS:
            raise ValueError(name)
        self.hooks[name].append(callback)

    async def invoke(self, name, value):
        for fn in self.hooks[name]:
            result = fn(value)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                value = result
        return value

    def steer(self, text):
        self.steering.append(text)

    def follow_up(self, text):
        self.followups.append(text)

    def abort(self):
        if self.task:
            self.task.cancel()

    def save(self, m):
        self.store.append(self.session, "message", asdict(m))

    def prepare_input(self, request):
        return request

    @staticmethod
    def _history_tokens(items):
        if not items:
            return 0
        return Request(messages=tuple(m for _, m in items)).estimate()

    async def _compact_prefix(self, items, keep, before):
        while keep > 0 and items[keep][1].role != "user":
            keep -= 1
        if keep < 2:
            return False
        old = [m for _, m in items[:keep]]
        leaf = self.store.leaf(self.session)
        if self.summarize:
            summary = await self.summarize(old)
            if self.store.leaf(self.session) != leaf:
                raise RuntimeError("history changed during compaction")
        else:
            limit = max(100, (self.window or before) // 4)
            summary = "\n".join(f"{m.role}: {m.content[:120]}" for m in old)[-limit:]
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("empty summary")
        # Reserve space for the prefix added by the session projection.
        estimate = Request(messages=(Message(role="user", content=summary),)).estimate()
        if estimate + 16 >= self._history_tokens(items[:keep]):
            return False
        self.store.append(
            self.session,
            "summary",
            dict(text=summary, keep=items[keep][0], tokens_before=before),
        )
        return True

    async def compact(self):
        """Summarize older turns and report estimated history tokens."""
        if self.task:
            raise RuntimeError("busy")
        self.task = asyncio.current_task()
        try:
            items = self.store.messages(self.session)
            before = self._history_tokens(items)
            changed = await self._compact_prefix(items, len(items) - 1, before)
            after = (
                self._history_tokens(self.store.messages(self.session))
                if changed
                else before
            )
            return dict(changed=changed, before=before, after=after)
        finally:
            self.task = None

    async def request(self):
        items = self.store.messages(self.session)
        system = (Message(role="system", content=self.prompt),) if self.prompt else ()
        r = Request(
            messages=system + tuple(m for _, m in items),
            tools=tuple(t.declaration() for t in self.tools.values()),
            max_tokens=self.max_tokens,
            session_id=self.session,
            thinking_level=self.thinking_level,
        )
        prepared = self.prepare_input(r)
        if self.window and prepared.estimate() >= min(
            self.window * 0.8, self.window - self.max_tokens
        ):
            i = len(items) - 1
            while (
                i > 0
                and replace(
                    r, messages=r.messages[len(system) + i - 1 :], tools=()
                ).estimate()
                < self.window * 0.4
            ):
                i -= 1
            if await self._compact_prefix(items, i, prepared.estimate()):
                r = replace(
                    r,
                    messages=system
                    + tuple(m for _, m in self.store.messages(self.session)),
                )
        r = self.prepare_input(r)
        for hook in ("transform_context", "to_llm", "prepare_request"):
            r = await self.invoke(hook, r)
        if self.window and r.estimate() + r.max_tokens > self.window:
            raise ValueError("context limit exceeded")
        return r

    async def batch(self, calls, emit):
        if len({c.id for c in calls}) != len(calls):
            raise ValueError("duplicate tool call")
        selected = [self.tools.get(c.name) for c in calls]
        parallel = all(t and t.read_only and not t.sequential for t in selected)
        limit = asyncio.Semaphore(self.parallel if parallel else 1)

        async def execute(c, t):
            async with limit:
                meta = dict(tool_call_id=c.id, tool_name=c.name)
                await emit("tool_execution_start", **meta, args=c.arguments)
                start = time.monotonic()
                last = None

                async def update(value):
                    nonlocal last
                    now = time.monotonic()
                    if last is None or now - last >= 0.1:
                        await emit(
                            "tool_execution_update", **meta, partial_result=value
                        )
                        last = now

                error = False
                try:
                    if not t or c.arguments_error:
                        raise ValueError("invalid tool request")
                    jsonschema.validate(c.arguments, t.parameters)
                    if self.authorize:
                        if not await self.authorize(t, c.arguments):
                            raise PermissionError
                    elif not t.read_only:
                        raise PermissionError
                    await self.invoke("before_tool_call", c)
                    value = await t.execute(c.arguments, update)
                    result = await self.invoke("after_tool_call", value)
                    content = (
                        result
                        if isinstance(result, str)
                        else json.dumps(result, ensure_ascii=False)
                    )
                except Exception as exc:
                    error = True
                    content = "Tool failed: " + type(exc).__name__
                m = Message(role="toolResult", content=content, is_error=error, **meta)
                await emit(
                    "tool_execution_end",
                    **meta,
                    result=content,
                    is_error=error,
                    duration_ms=round((time.monotonic() - start) * 1000),
                )
                return m

        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(execute(c, t))
                for c, t in zip(calls, selected, strict=True)
            ]
        return [t.result() for t in tasks]

    async def run(self, text, emit, *, images=()):
        if self.task:
            raise RuntimeError("busy")
        self.task = asyncio.current_task()
        pending = []
        status = "error"
        try:
            await emit("agent_start", session=self.session)
            if isinstance(text, Message):
                if text.role != "user" or images:
                    raise ValueError("expected one user message")
                self.save(text)
            else:
                self.save(Message(role="user", content=text, images=tuple(images)))
            turn = 0
            while True:
                turn += 1
                await emit("turn_start", turn=turn)
                request = await self.request()
                await emit("message_start", role="assistant")
                answer = ""
                response_images = []
                done = None
                async for chunk in self.provider(request):
                    response_images.extend(chunk.images)
                    if chunk.text or chunk.thinking:
                        answer += chunk.text
                        await emit(
                            "message_update",
                            delta=chunk.text,
                            thinking_delta=chunk.thinking,
                        )
                    if chunk.finish:
                        done = chunk
                if not done:
                    raise RuntimeError("missing finish")
                if len({c.id for c in done.calls}) != len(done.calls):
                    raise ValueError("duplicate tool call")
                m = Message(
                    role="assistant",
                    content=answer,
                    calls=done.calls,
                    images=tuple(response_images),
                )
                self.save(m)
                pending = list(done.calls)
                if done.usage:
                    self.store.append(self.session, "usage", asdict(done.usage))
                await emit("message_end", message=asdict(m))
                results = await self.batch(pending, emit) if pending else []
                for result in results:
                    self.save(result)
                    pending.pop(0)
                    await emit("message_end", message=asdict(result))
                await self.invoke("finish_turn", done)
                await emit("turn_end", turn=turn)
                queue = (
                    self.steering
                    if self.steering
                    else self.followups
                    if not results
                    else None
                )
                if queue:
                    while queue:
                        self.save(Message(role="user", content=queue.popleft()))
                elif not results:
                    status = "completed"
                    return answer
                await self.invoke("prepare_next_turn", self)
        except asyncio.CancelledError:
            status = "aborted"
            raise
        finally:
            self.task = None
            for c in pending:
                self.save(
                    Message(
                        role="toolResult",
                        tool_name=c.name,
                        tool_call_id=c.id,
                        content="Interrupted",
                        is_error=True,
                    )
                )
            await emit("agent_end", status=status)
