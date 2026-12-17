import asyncio
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from ..ai.types import Tool


@dataclass(frozen=True)
class Task:
    title: str
    dependencies: tuple[str, ...] = ()
    owner: str = ""
    state: str = "open"
    revision: int = 0
    parent_id: str | None = None


class Board:
    def __init__(self, store, session):
        self.store, self.session = store, session

    def tasks(self):
        result = {}
        for _, kind, data in self.store.history(self.session):
            if kind == "team":
                result[data["id"]] = Task(**data["task"])
            elif kind == "team_complete":
                result.update({k: Task(**v) for k, v in data.items()})
        return result

    def create(self, title, dependencies=(), *, parent_id=None):
        tasks = self.tasks()
        if parent_id is not None and (
            parent_id not in tasks or tasks[parent_id].state == "done"
        ):
            raise ValueError("invalid parent")
        if len(tasks) >= 256 or set(dependencies) - tasks.keys():
            raise ValueError("invalid dependency or limit")
        key = uuid4().hex
        self.store.append(
            self.session,
            "team",
            dict(id=key, task=asdict(Task(title, dependencies, parent_id=parent_id))),
        )
        return key

    def complete_tree(self, key):
        tasks = self.tasks()
        if key not in tasks:
            raise KeyError(key)
        selected = {key}
        for k, t in tasks.items():
            if t.parent_id in selected:
                selected.add(k)
        if any(
            tasks[d].state != "done"
            for k in selected
            for d in tasks[k].dependencies
            if d not in selected
        ):
            raise ValueError("blocked")
        updates = {
            k: asdict(replace(tasks[k], state="done", revision=tasks[k].revision + 1))
            for k in selected
            if tasks[k].state != "done"
        }
        if updates:
            self.store.append(self.session, "team_complete", updates)

    def transition(self, key, actor, revision, state):
        tasks = self.tasks()
        task = tasks[key]
        if task.revision != revision:
            raise ValueError("stale revision")
        if not actor or (task.owner and actor != task.owner):
            raise PermissionError
        if any(tasks[d].state != "done" for d in task.dependencies):
            raise ValueError("blocked")
        if (
            state
            not in {"open": ["claimed"], "claimed": ["done", "open"], "done": []}[
                task.state
            ]
        ):
            raise ValueError("invalid transition")
        if state == "done" and any(
            t.parent_id == key and t.state != "done" for t in tasks.values()
        ):
            raise ValueError("children incomplete")
        new = replace(
            task,
            state=state,
            owner=actor if state != "open" else "",
            revision=revision + 1,
        )
        self.store.append(self.session, "team", dict(id=key, task=asdict(new)))


class Team:
    def __init__(self, parent, factory):
        self.parent, self.factory = parent, factory
        self.running = {}

    def spawn(self, text, *, fork=False, notify=True):
        if getattr(self.parent, "child", False) or len(self.running) >= 4:
            raise RuntimeError("child limit")
        key = uuid4().hex
        session = self.parent.session
        child = self.factory(key)
        if child.session != key or child.store is not self.parent.store:
            raise ValueError("invalid child session")
        child.child = True
        if fork:
            if self.parent.task:
                raise RuntimeError("fork requires a settled branch")
            self.parent.store.fork(self.parent.session, key)

        async def discard(*args, **kwargs):
            pass

        async def run():
            return await child.run(text, discard)

        def settled(task):
            self.running.pop(key)
            if not notify:
                return
            status = (
                "aborted"
                if task.cancelled()
                else "failed"
                if task.exception()
                else "completed"
            )
            text = task.result()[:500] if status == "completed" else ""
            self.parent.store.append(
                session,
                "notice",
                dict(child=key, status=status, result=text),
            )

        task = asyncio.create_task(run())
        self.running[key] = task
        task.add_done_callback(settled)
        return key

    async def wait(self):
        await asyncio.gather(*self.running.values(), return_exceptions=True)


def collaboration_tools(agent, team):
    def board():
        return Board(agent.store, agent.session_id)

    async def create(args, update):
        return board().create(**args)

    async def listing(args, update):
        return {k: asdict(t) for k, t in board().tasks().items()}

    async def change(args, update):
        board().transition(actor=agent.session_id, **args)
        return "updated"

    async def spawn(args, update):
        key = team.spawn(args["task"], notify=False)
        job = team.running[key]
        try:
            return {"id": key, "result": await job}
        except asyncio.CancelledError:
            job.cancel()
            raise

    def tool(name, fn, description, fields, required):
        return Tool(
            name=name,
            description=description,
            category="exec",
            read_only=False,
            execute=fn,
            parameters=dict(
                type="object",
                properties=fields,
                required=required,
                additionalProperties=False,
            ),
        )

    string = dict(type="string", minLength=1)
    return [
        tool(
            "subagent",
            spawn,
            "Delegate a task to an isolated child",
            dict(task=string),
            ["task"],
        ),
        tool(
            "task_create",
            create,
            "Create a task or subtask",
            dict(
                title=string,
                parent_id=string,
                dependencies=dict(type="array", items=string),
            ),
            ["title"],
        ),
        tool("task_list", listing, "List tasks and revisions", {}, []),
        tool(
            "task_update",
            change,
            "Claim, release or finish one task",
            dict(
                key=string,
                revision=dict(type="integer"),
                state=dict(enum=["claimed", "open", "done"]),
            ),
            ["key", "revision", "state"],
        ),
    ]
