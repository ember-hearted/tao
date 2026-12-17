import asyncio
from dataclasses import asdict, dataclass, replace
from uuid import uuid4


@dataclass(frozen=True)
class Task:
    title: str
    dependencies: tuple[str, ...] = ()
    owner: str = ""
    state: str = "open"
    revision: int = 0


class Board:
    def __init__(self, store, session):
        self.store, self.session = store, session

    def tasks(self):
        return {
            d["id"]: Task(**d["task"])
            for _, kind, d in self.store.history(self.session)
            if kind == "team"
        }

    def create(self, title, dependencies=()):
        tasks = self.tasks()
        if len(tasks) >= 256 or set(dependencies) - tasks.keys():
            raise ValueError("invalid dependency or limit")
        key = uuid4().hex
        self.store.append(
            self.session, "team", dict(id=key, task=asdict(Task(title, dependencies)))
        )
        return key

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

    def spawn(self, text, *, fork=False):
        if getattr(self.parent, "child", False) or len(self.running) >= 4:
            raise RuntimeError("child limit")
        key = uuid4().hex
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
            status = (
                "aborted"
                if task.cancelled()
                else "failed"
                if task.exception()
                else "completed"
            )
            text = task.result()[:500] if status == "completed" else ""
            self.parent.store.append(
                self.parent.session,
                "notice",
                dict(child=key, status=status, result=text),
            )

        task = asyncio.create_task(run())
        self.running[key] = task
        task.add_done_callback(settled)
        return key

    async def wait(self):
        await asyncio.gather(*self.running.values(), return_exceptions=True)
