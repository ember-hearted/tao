import asyncio

import httpx
import pytest

from tao.ai import Chunk, ToolCall
from tao.app.cli import echo, terminal
from tao.app.web import create_app
from tao.runtime import AgentProfile, GeneralAgent, Permissions, Store, Supervisor
from tao.runtime.supervisor import roster


def delegate(*names, stage="实现"):
    jobs = [dict(name=n, stage=stage, task=f"{n}负责{stage}") for n in names]
    return Chunk(
        finish="toolUse",
        calls=(ToolCall(id=stage, name="subagent", arguments={"assignments": jobs}),),
    )


async def ignore(*a, **k):
    pass


async def test_parallel_slices_resume_across_restart(tmp_path):
    path = tmp_path / "history.db"
    store = Store(path)
    events = []
    calls = {}
    gate = asyncio.Event()

    async def provider(r):
        if r.session_id == "main":
            assert [t["name"] for t in r.tools] == ["subagent"]
            if r.messages[-1].role == "user":
                if r.messages[-1].content == "start":
                    yield delegate("检索", "展示")
                else:
                    assert "检索" in r.messages[0].content
                    yield delegate("检索", stage="验收")
            else:
                assert (
                    r.messages[-1].role == "toolResult" and not r.messages[-1].is_error
                )
                yield Chunk(text="汇总", finish="stop")
        else:
            assert "subagent" not in [t["name"] for t in r.tools]
            calls.setdefault(r.session_id, []).append(r)
            if len(calls) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), 1)
            yield Chunk(text="子任务完成", finish="stop")

    def build(s):
        return GeneralAgent(
            provider, store, s, team=True, permissions=Permissions("allow")
        )

    async def emit(kind, **data):
        events.append((kind, data))

    assert await Supervisor(build("main"), build).run("start", emit) == "汇总"
    original = roster(store, "main")
    assert set(original) == {"检索", "展示"}
    assert all(w.status == "completed" for w in original.values())
    assert [e["delta"] for k, e in events if k == "message_update"] == ["汇总"]
    assert len([k for k, _ in events if k == "worker_delta"]) == 2
    store.close()
    store = Store(path)
    await Supervisor(build("main"), build).run("continue", emit)
    owner = roster(store, "main")["检索"]
    assert owner.id == original["检索"].id and owner.step == 2
    assert len(calls) == 2
    history = calls[owner.id][-1].messages
    assert any(m.content == "检索负责实现" for m in history)
    assert not any(m.content == "展示负责实现" for m in history)
    store.close()


async def test_permissions_and_failures():
    store = Store()

    async def provider(r):
        if r.session_id != "main":
            raise ValueError("private error")
        if r.messages[-1].role == "user":
            yield delegate("校验")
        else:
            yield Chunk(text="done", finish="stop")

    def build(s):
        return GeneralAgent(provider, store, s, permissions=Permissions("allow"))

    with pytest.raises(PermissionError):
        Supervisor(GeneralAgent(provider, profile=AgentProfile(tools=())), build)
    read_only = GeneralAgent(provider, store, "main")
    await Supervisor(read_only, build).run("test", ignore)
    assert not roster(store, "main")
    await Supervisor(build("main"), build).run("again", ignore)
    assert roster(store, "main")["校验"].status == "failed"
    assert "private error" not in str(store.history("main"))


async def test_abort_and_exclusive_lock():
    entered = asyncio.Event()

    async def provider(r):
        if r.session_id == "m":
            yield delegate("test")
        else:
            entered.set()
            await asyncio.Event().wait()

    store = Store()

    def factory(s):
        return GeneralAgent(provider, store, s, permissions=Permissions("allow"))

    app = create_app(factory, "test")
    async with app.router.lifespan_context(app), client(app) as c:
        key = (
            await c.post("/sessions/m/runs", json={"text": "go", "supervisor": True})
        ).json()["run"]
        await asyncio.wait_for(entered.wait(), 2)
        child = roster(store, "m")["test"].id
        page = (await c.get("/sessions/m/overview")).json()
        assert page["workers"][0]["status"] == "running"
        assert (await c.post("/sessions/m/compact", json={})).status_code == 409
        assert (
            await c.post(f"/sessions/{child}/runs", json=dict(parent_id="m", text="hi"))
        ).status_code == 409
        assert (
            await c.post(f"/runs/{key}/steer", json={"text": "/compact"})
        ).status_code == 409
        await c.post(f"/runs/{key}/abort")
        events = await asyncio.wait_for(c.get(f"/runs/{key}/events"), 2)
        assert "cancelled" in events.text
        assert roster(store, "m")["test"].status == "cancelled"


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test"},
    )


async def test_web_child_followup_and_compact():
    store = Store()

    async def provider(r):
        if r.session_id == "m" and r.messages[-1].role == "user":
            yield delegate("test")
        else:
            yield Chunk(text="ok", finish="stop")

    def factory(s):
        return GeneralAgent(provider, store, s, permissions=Permissions("allow"))

    app = create_app(factory, "test")
    async with app.router.lifespan_context(app), client(app) as c:
        key = (
            await c.post("/sessions/m/runs", json={"text": "go", "supervisor": True})
        ).json()["run"]
        await c.get(f"/runs/{key}/events")
        page = (await c.get("/sessions/m/overview")).json()
        (worker,) = page["workers"]
        assert worker["status"] == "completed"
        url = "/sessions/" + worker["id"]
        for invalid in (
            {},
            {"parent_id": "other"},
            {"parent_id": "m", "supervisor": True},
        ):
            assert (
                await c.post(url + "/runs", json=dict(text="more", **invalid))
            ).status_code in (404, 422)
        key = (
            await c.post(url + "/runs", json=dict(text="more", parent_id="m"))
        ).json()["run"]
        events = await c.get(f"/runs/{key}/events")
        assert "worker_status" in events.text
        assert (await c.get(url + "/overview")).json()["messages"][-2][
            "content"
        ] == "more"
        result = await c.post(url + "/compact", json=dict(parent_id="m"))
        assert result.json()["changed"]
        assert len((await c.get(url + "/overview")).json()["messages"]) == 4
        assert (await c.get("/sessions/m/overview")).json()["messages"] == page[
            "messages"
        ]


async def test_cli_compact(capsys):
    agent = GeneralAgent(echo)
    for text in ["first", "last"]:
        await agent.run(text, ignore)
    await terminal(agent, "/compact")
    assert "已压缩" in capsys.readouterr().out
    assert all(m.content != "/compact" for _, m in agent.store.messages(agent.session))


async def test_two_stages_in_one_run_with_worker_approval(tmp_path):
    from tao.ai.types import Tool
    from tao.runtime.supervisor import worker_context

    store = Store()
    (tmp_path / "AGENTS.md").write_text("workspace rule")
    calls, approvals, ids = [], [], []

    async def provider(r):
        if r.session_id == "root":
            assert "workspace rule" in r.messages[1].content
            assert "custom rule" in r.messages[0].content
            assert [t["name"] for t in r.tools] == ["subagent"]
            count = sum(m.role == "toolResult" for m in r.messages)
            if count < 2:
                yield delegate("研发", stage=["开发", "验证"][count])
            else:
                yield Chunk(text="交付", finish="stop")
        else:
            ids.append(r.session_id)
            if r.messages[-1].content == "研发负责开发":
                yield Chunk(
                    finish="toolUse",
                    calls=(ToolCall(id="w", name="apply", arguments={}),),
                )
            else:
                assert any(m.content == "updated" for m in r.messages)
                yield Chunk(text="检查完成", finish="stop")

    async def execute(args, update):
        calls.append(worker_context.get())
        return "updated"

    async def confirm(tool, args):
        approvals.append((worker_context.get(), tool.name))
        return True

    def build(s):
        return GeneralAgent(
            provider,
            store,
            s,
            root=tmp_path,
            profile=AgentProfile(rules="custom rule"),
            tools=[
                Tool(
                    name="apply",
                    parameters={"type": "object"},
                    description="update",
                    read_only=False,
                    execute=execute,
                )
            ],
            permissions=Permissions("ask", confirm=confirm),
        )

    agent = Supervisor(build("root"), build)
    assert await agent.run("go", ignore) == "交付"
    w = roster(store, "root")["研发"]
    assert w.step == 2 and w.stage == "验证"
    assert ids == [w.id] * 3
    assert calls == ["研发"]
    assert approvals == [(None, "subagent"), ("研发", "apply"), (None, "subagent")]


async def test_literal_compact_is_not_an_agent_run():
    store = Store()
    app = create_app(lambda s: GeneralAgent(echo, store, s), "test")
    async with app.router.lifespan_context(app), client(app) as c:
        resp = await c.post("/sessions/worker-data/runs", json={"text": " /compact "})
        assert resp.status_code == 200
        assert resp.json() == {"changed": False, "before": 0, "after": 0}
        assert not store.history("worker-data")
        assert (await c.post("/sessions/worker-data/compact")).json() == resp.json()
        assert (
            await c.post(
                "/sessions/worker-data/runs",
                json={"text": "/compact", "images": ["test"]},
            )
        ).status_code == 422
