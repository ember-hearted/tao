import json

import pytest

from tao import AgentProfile, GeneralAgent, Permissions, Runtime
from tao.agent import Agent
from tao.ai import Message, Tool, ToolCall
from tao.app.cli import echo
from tao.runtime import Extension, Host
from tao.runtime.context import prune
from tao.runtime.team import Board


async def sink(*args, **kwargs):
    pass


async def test_boundaries(tmp_path):
    assert issubclass(GeneralAgent, Runtime) and issubclass(Runtime, Agent)
    runtime = Runtime(echo)
    assert not runtime.tools and not runtime.hooks
    a = GeneralAgent(echo, root=tmp_path, write=True, execute=True)
    assert list(a.tools) == ["read", "ls", "find", "grep", "write", "edit", "bash"]
    assert a.hooks["transform_context"] == [prune]
    assert [t.category for t in a.tools.values()] == ["read"] * 4 + [
        "write",
        "write",
        "exec",
    ]
    with pytest.raises(ValueError):
        GeneralAgent(echo, write=True)
    assert not await a.permissions(a.tools["bash"], {})
    a.set_session_info("new")
    assert a.store.session_info(a.session_id)["title"] == "new"


async def test_switch():
    h = Host()
    a = GeneralAgent(echo, session="old", host=h, permissions=Permissions("allow"))
    a.steer("old")
    a._sync_session_id("new")
    assert not a.steering
    (result,) = await a.batch(
        [
            ToolCall(
                id="1",
                name="schedule_create",
                arguments=dict(title="demo", after_seconds=60, text="run"),
            )
        ],
        sink,
    )
    assert not result.is_error and len(h.jobs()) == 1
    assert h.jobs()[0]["target"] == "new" and "session_id" not in h.jobs()[0]
    assert (await a.request()).session_id == "new"
    with pytest.raises(ValueError):
        a.set_session_id("")
    h.close()


async def test_profile_context(tmp_path):
    path = tmp_path / ".agents/profiles"
    path.mkdir(parents=True)
    (path / "audit.json").write_text(
        json.dumps(
            dict(
                name="audit", tools=["read", "load_skill"], docs="docs", addendum="end"
            )
        )
    )
    skill = tmp_path / ".agents/skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: useful\n---\nbody"
    )
    project = tmp_path / "AGENTS.md"
    project.write_text("project rules")
    profile = AgentProfile.discover("audit", tmp_path)
    a = GeneralAgent(echo, profile=profile, files=True, root=tmp_path)
    assert list(a.tools) == ["read", "load_skill"]
    a.save(Message(role="user", content="first"))
    system, context, user = (await a.request()).messages
    assert (
        context.role == "user"
        and "project rules" in context.content
        and "project rules" not in system.content
    )
    assert user.content == "first"
    tags = [
        "preamble",
        "tools",
        "rules",
        "docs",
        "addendum",
        "project_context",
        "skills",
        "cwd",
    ]
    assert sorted(tags, key=lambda t: system.content.index("<" + t + ">")) == tags
    assert "useful" in system.content
    assert (await a.request()).messages[1] is context
    project.write_text("changed")
    assert "changed" in (await a.request()).messages[1].content
    project.unlink()
    assert len((await a.request()).messages) == 2
    assert len(a.store.messages(a.session)) == 1
    with pytest.raises(ValueError):
        AgentProfile.discover("../audit", tmp_path)
    with pytest.raises(PermissionError):
        a.register(GeneralAgent(echo, root=tmp_path, write=True).tools["write"])


async def test_sections():
    first, second = Extension(), Extension()
    first.register_section("rules", "first")
    first.register_section("extra", "extra", order=1050)
    second.register_section("rules", "second")
    with pytest.raises(ValueError):
        second.register_section("rules", "again")
    agent = GeneralAgent(echo, extensions=[first, second])
    agent.save(Message(role="user", content="test"))
    prompt = (await agent.request()).messages[0].content
    assert "first" not in prompt and prompt.index("<extra>") < prompt.index("<rules>")
    whole = Extension()
    whole.register_section("all", "complete", complete=True)
    whole.install(agent)
    assert (await agent.request()).messages[0].content == "complete"
    agent.force_system_prompt = "forced"
    assert (await agent.request()).messages[0].content == "forced"


async def test_policy():
    decisions = []

    async def approve(t, args):
        decisions.append(t.name)
        return True

    profile = AgentProfile(approvals={"task_create": "allow", "task_list": "read-only"})
    a = GeneralAgent(
        echo,
        team=True,
        profile=profile,
        permissions=Permissions("ask", confirm=approve),
    )
    assert all(t.category == "exec" for t in a.tools.values())
    assert not any("delete" in name for name in a.tools)
    assert not await a.permissions(a.tools["task_list"], {})
    assert await a.permissions(a.tools["task_create"], {})
    assert decisions == ["task_create"]
    with pytest.raises(ValueError):
        Permissions("on")
    with pytest.raises(ValueError):
        Tool(
            name="x",
            read_only=True,
            category="exec",
            description="",
            parameters={},
            execute=sink,
        )
    (result,) = await a.batch(
        [ToolCall(id="1", name="subagent", arguments=dict(task="test"))], sink
    )
    assert json.loads(result.content)["result"] == "test"
    assert decisions[-1] == "subagent"
    assert not a.store.messages(a.session)


def test_tree():
    a = GeneralAgent(echo)
    board = Board(a.store, a.session)
    root = board.create("root")
    child = board.create("child", parent_id=root)
    board.create("leaf", parent_id=child)
    other = board.create("other")
    board.complete_tree(root)
    assert all(t.state == "done" for k, t in board.tasks().items() if k != other)
    assert board.tasks()[other].state == "open"
    leaf = a.store.leaf(a.session)
    board.complete_tree(root)
    assert a.store.leaf(a.session) == leaf


async def test_active_session_cannot_be_retargeted():
    a = Runtime(echo, session="s")

    async def emit(event, **data):
        if event == "agent_start":
            with pytest.raises(RuntimeError):
                a.set_session_id("b")

    await a.run("test", emit)
    assert a.session_id == "s"
