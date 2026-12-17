import asyncio

import httpx
import pytest

from tao import GeneralAgent, Permissions
from tao.ai import Chunk, ToolCall
from tao.app.cli import echo
from tao.app.relay import MemoryRelay
from tao.app.web import create_app
from tao.runtime import Host, Store


async def test_independent_inbox(tmp_path):
    host = Host(tmp_path / "queue.db", clock=lambda: 1)
    store = Store()

    delivered = asyncio.Event()

    async def provider(req):
        async for chunk in echo(req):
            yield chunk
        delivered.set()

    def factory(s):
        return GeneralAgent(provider, store, s)

    host.schedule(title="digest", text="work", after_seconds=1)
    host.clock = lambda: 2
    app = create_app(factory, "token", host=host)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/schedules")).status_code == 401
            client.headers["Authorization"] = "Bearer token"
            await asyncio.wait_for(delivered.wait(), 3)
            data = (await client.get("/schedules")).json()
            assert not data["jobs"]
            (receipt,) = data["receipts"]
            assert receipt["answer"] == "work"
            msg, answer = store.messages(receipt["destination"])
            assert (
                msg[1].source == "schedule"
                and msg[1].source_id == receipt["message_id"]
            )
            assert answer[1].content == "work"
            assert not store.history("origin")
    host.close()
    store.close()


@pytest.mark.parametrize("decision", [True, False])
async def test_approval_decided_once(decision):
    host = Host()
    store = Store()

    async def provider(req):
        if req.messages[-1].role == "user":
            yield Chunk(
                calls=(
                    ToolCall(
                        id="1",
                        name="schedule_create",
                        arguments={"title": "job", "text": "test", "after_seconds": 60},
                    ),
                ),
                finish="toolUse",
            )
        else:
            yield Chunk(text="end", finish="stop")

    def factory(s):
        return GeneralAgent(
            provider, store, s, permissions=Permissions("ask"), host=host
        )

    relay = MemoryRelay()
    app = create_app(factory, "test", relay=relay)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as c:
            key = (await c.post("/sessions/a/runs", json={"text": "run"})).json()["run"]
            cursor = 0
            async with asyncio.timeout(2):
                while True:
                    page = await relay.read(key + ":tao", cursor, True)
                    cursor = page.seq
                    approval = next(
                        (e["id"] for e in page.rows if e["type"] == "approval_request"),
                        None,
                    )
                    if approval:
                        break
            url = f"/runs/{key}/approvals/{approval}"
            assert (await c.post(url, json={"allow": decision})).status_code == 200
            assert (await c.post(url, json={"allow": True})).status_code == 409
            assert "agent_end" in (await c.get(f"/runs/{key}/events")).text
            assert bool(host.jobs()) == decision
    host.close()
    store.close()
