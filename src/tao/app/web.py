import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..ai.images import prepare_images
from ..ai.models import Model, ModelCatalog
from ..runtime.team import Board
from .relay import MemoryRelay, Relay, stream


class Prompt(BaseModel):
    text: str = Field(default="", max_length=100000)
    images: list[str] = Field(default_factory=list, max_length=20)
    model_id: str | None = None


class Approval(BaseModel):
    allow: bool = Field(strict=True)


class Run:
    def __init__(self, agent, key, relay):
        self.agent, self.key, self.relay = agent, key, relay
        self.raw, self.ag = key + ":tao", key + ":ag-ui"
        self.mid = None
        self.task = None
        self.pending = {}

    async def confirm(self, tool, args):
        key = uuid4().hex
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            await self.emit("approval_request", id=key, tool_name=tool.name, args=args)
            return await asyncio.wait_for(future, 120)
        except TimeoutError:
            return False
        finally:
            self.pending.pop(key, None)

    async def emit(self, kind, **data):
        await self.relay.publish(self.raw, dict(type=kind, **data))

        async def send(type, **rest):
            await self.relay.publish(self.ag, dict(type=type, **rest))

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

    async def start(self, text, images):
        try:
            await self.agent.run(text, self.emit, images=images)
        except Exception:
            # Agent emits the terminal event even on failure.
            return
        finally:
            for key in (self.raw, self.ag):
                await self.relay.finish(key)


def create_app(
    factory,
    token,
    *,
    relay: Relay | None = None,
    catalog=None,
    model_factory=None,
    host=None,
    default_config=None,
):
    if not token:
        raise ValueError("missing bearer token")
    relay = relay if relay is not None else MemoryRelay()
    catalog = catalog or ModelCatalog()
    runs = {}
    busy = {}

    async def auth(authorization: str = Header(default="")):
        if not secrets.compare_digest(
            authorization.encode(), ("Bearer " + token).encode()
        ):
            raise HTTPException(401)

    async def deliver(session, text):
        while session in busy:
            await busy[session].wait()
        busy[session] = asyncio.Event()
        try:

            async def discard(*args, **kwargs):
                pass

            agent = factory(session)
            return await agent.run(text, discard)
        finally:
            busy.pop(session).set()

    @asynccontextmanager
    async def lifespan(app):
        worker = asyncio.create_task(host.serve(deliver)) if host else None
        try:
            yield
        finally:
            if worker:
                worker.cancel()
            for run in runs.values():
                run.agent.abort()
            await asyncio.gather(
                *(r.task for r in runs.values() if r.task),
                *([worker] if worker else []),
                return_exceptions=True,
            )
            await relay.close()

    app = FastAPI(lifespan=lifespan)
    app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).with_name("static")),
        name="static",
    )

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return Path(__file__).with_name("index.html").read_text(encoding="utf8")

    api = APIRouter(dependencies=[Depends(auth)])

    def lookup(key):
        if key not in runs:
            raise HTTPException(404)
        return runs[key]

    @api.get("/models")
    async def models():
        return catalog.list()

    @api.put("/models")
    async def save_model(config: Model):
        return catalog.save(config.model_dump())

    @api.delete("/models/{model_id:path}")
    async def delete_model(model_id: str):
        try:
            catalog.delete(model_id)
        except KeyError as e:
            raise HTTPException(404) from e
        return {"ok": True}

    @api.get("/schedules")
    async def schedules():
        return dict(
            jobs=host.jobs() if host else [],
            receipts=host.store.receipts() if host else [],
        )

    @api.get("/sessions/{session}/overview")
    async def overview(session: str):
        store = factory(session).store
        return dict(
            **store.session_info(session),
            messages=[
                data
                for _, kind, data in store.history(session)
                if kind == "message" and data["role"] in ("user", "assistant")
            ],
            tasks=[
                dict(id=k, **asdict(t))
                for k, t in Board(store, session).tasks().items()
            ],
        )

    @api.post("/sessions/{session}/tasks/{key}/complete")
    async def complete(session: str, key: str):
        try:
            Board(factory(session).store, session).complete_tree(key)
        except KeyError as e:
            raise HTTPException(404) from e
        except ValueError as e:
            raise HTTPException(409) from e
        return {"ok": True}

    @api.post("/sessions/{session}/runs", status_code=202)
    async def start(session: str, p: Prompt):
        if not p.text.strip() and not p.images:
            raise HTTPException(422)
        if session in busy:
            raise HTTPException(409)
        busy[session] = asyncio.Event()
        try:
            try:
                config = catalog.get(p.model_id) if p.model_id else default_config
                if p.model_id and not model_factory:
                    raise ValueError("model selection unavailable")
                agent = (
                    model_factory(session, config) if p.model_id else factory(session)
                )
                images = (
                    await asyncio.to_thread(prepare_images, p.images, config or {})
                    if p.images
                    else ()
                )
            except (KeyError, ValueError) as e:
                raise HTTPException(422, "Invalid model or image") from e
            if len(runs) >= 32:
                old = next(
                    (k for k, v in runs.items() if v.task and v.task.done()), None
                )
                if not old:
                    raise HTTPException(429)
                previous = runs.pop(old)
                for channel in (previous.raw, previous.ag):
                    await relay.discard(channel)
            key = uuid4().hex
            r = runs[key] = Run(agent, key, relay)
            if hasattr(agent, "permissions"):
                agent.permissions.confirm = r.confirm
            try:
                for channel in (r.raw, r.ag):
                    await relay.open(channel)
            except BaseException:
                runs.pop(key)
                raise
            r.task = asyncio.create_task(r.start(p.text, images))
            r.task.add_done_callback(lambda _: busy.pop(session).set())
            return {"run": key}
        except BaseException:
            busy.pop(session).set()
            raise

    @api.get("/runs/{key}/events")
    async def events(
        key: str,
        format: Literal["tao", "ag-ui"] = "tao",
        since: int = 0,
        last_event_id: int | None = Header(default=None),
    ):
        channel = f"{key}:{format}"
        pos = last_event_id if last_event_id is not None else since
        try:
            page = await relay.read(channel, pos)
        except KeyError as e:
            raise HTTPException(404) from e
        except ValueError as e:
            raise HTTPException(409) from e
        return StreamingResponse(
            stream(relay, channel, pos, page),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @api.post("/runs/{key}/approvals/{approval_id}")
    async def approval(key: str, approval_id: str, p: Approval):
        future = lookup(key).pending.get(approval_id)
        if not future or future.done():
            raise HTTPException(409)
        future.set_result(p.allow)
        return {"ok": True}

    @api.post("/runs/{key}/abort")
    async def abort(key: str):
        lookup(key).agent.abort()

    @api.post("/runs/{key}/steer")
    async def steer(key: str, p: Prompt):
        r = lookup(key)
        if r.task.done():
            raise HTTPException(409)
        if not p.text or p.images:
            raise HTTPException(422)
        r.agent.steer(p.text)

    app.include_router(api)
    return app
