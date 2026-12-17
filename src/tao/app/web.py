import asyncio
import json
import secrets
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field


class Prompt(BaseModel):
    text: str = Field(min_length=1, max_length=100000)


class Buffer:
    def __init__(self):
        self.events = deque(maxlen=1000)
        self.seq = 0
        self.done = False
        self.changed = asyncio.Condition()

    async def publish(self, event):
        async with self.changed:
            self.seq += 1
            self.events.append((self.seq, event))
            self.changed.notify_all()

    async def stream(self, since):
        while True:
            async with self.changed:
                if since == self.seq and not self.done:
                    try:
                        await asyncio.wait_for(self.changed.wait(), 15)
                    except TimeoutError:
                        pass
                if since < self.seq - len(self.events):
                    yield_gap = True
                    rows = []
                else:
                    yield_gap = False
                    rows = [row for row in self.events if row[0] > since]
                done = self.done
            if yield_gap:
                yield "event: gap\ndata: {}\n\n"
                return
            for since, event in rows:
                yield f"id: {since}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if done:
                return
            if not rows:
                yield ": keep-alive\n\n"


class Run:
    def __init__(self, agent, key):
        self.agent, self.key = agent, key
        self.raw, self.ag = Buffer(), Buffer()
        self.mid = None
        self.task = None

    async def emit(self, kind, **data):
        await self.raw.publish(dict(type=kind, **data))

        async def send(type, **rest):
            await self.ag.publish(dict(type=type, **rest))

        ids = dict(threadId=self.agent.session, runId=self.key)
        if kind == "agent_start":
            await send("RUN_STARTED", **ids)
        if kind == "message_update" and data["delta"]:
            if not self.mid:
                self.mid = uuid4().hex
                await send("TEXT_MESSAGE_START", messageId=self.mid, role="assistant")
            await send("TEXT_MESSAGE_CONTENT", messageId=self.mid, delta=data["delta"])
        if kind == "message_end" and self.mid:
            await send("TEXT_MESSAGE_END", messageId=self.mid)
            self.mid = None
        if kind == "tool_execution_start":
            cid = data["tool_call_id"]
            await send(
                "TOOL_CALL_START", toolCallId=cid, toolCallName=data["tool_name"]
            )
            await send("TOOL_CALL_ARGS", toolCallId=cid, delta=json.dumps(data["args"]))
            await send("TOOL_CALL_END", toolCallId=cid)
        if kind == "tool_execution_end":
            await send(
                "TOOL_CALL_RESULT",
                messageId=uuid4().hex,
                toolCallId=data["tool_call_id"],
                content=data["result"],
                role="tool",
            )
        if kind == "agent_end":
            if data["status"] == "completed":
                await send("RUN_FINISHED", **ids)
            else:
                await send("RUN_ERROR", message=data["status"])

    async def start(self, text):
        try:
            await self.agent.run(text, self.emit)
        except Exception:
            return
        finally:
            for buf in (self.raw, self.ag):
                async with buf.changed:
                    buf.done = True
                    buf.changed.notify_all()


def create_app(factory, token):
    if not token:
        raise ValueError("missing bearer token")
    runs = {}

    async def auth(authorization: str = Header(default="")):
        if not secrets.compare_digest(
            authorization.encode(), ("Bearer " + token).encode()
        ):
            raise HTTPException(401)

    @asynccontextmanager
    async def lifespan(app):
        yield
        for run in runs.values():
            run.agent.abort()
        await asyncio.gather(*(r.task for r in runs.values()), return_exceptions=True)

    app = FastAPI(lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return Path(__file__).with_name("index.html").read_text(encoding="utf8")

    def lookup(key):
        if key not in runs:
            raise HTTPException(404)
        return runs[key]

    @app.post("/sessions/{session}/runs", dependencies=[Depends(auth)], status_code=202)
    async def start(session: str, p: Prompt):
        if any(r.agent.session == session and not r.task.done() for r in runs.values()):
            raise HTTPException(409)
        if len(runs) >= 32:
            old = next((k for k, v in runs.items() if v.task.done()), None)
            if not old:
                raise HTTPException(429)
            del runs[old]
        key = uuid4().hex
        r = runs[key] = Run(factory(session), key)
        r.task = asyncio.create_task(r.start(p.text))
        return {"run": key}

    @app.get("/runs/{key}/events", dependencies=[Depends(auth)])
    async def events(
        key: str,
        format: Literal["tao", "ag-ui"] = "tao",
        since: int = 0,
        last_event_id: int | None = Header(default=None),
    ):
        r = lookup(key)
        buf = r.raw if format == "tao" else r.ag
        pos = last_event_id if last_event_id is not None else since
        if not buf.seq - len(buf.events) <= pos <= buf.seq:
            raise HTTPException(409)
        return StreamingResponse(
            buf.stream(pos),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.post("/runs/{key}/abort", dependencies=[Depends(auth)])
    async def abort(key: str):
        lookup(key).agent.abort()

    @app.post("/runs/{key}/steer", dependencies=[Depends(auth)])
    async def steer(key: str, p: Prompt):
        r = lookup(key)
        if r.task.done():
            raise HTTPException(409)
        r.agent.steer(p.text)

    return app
