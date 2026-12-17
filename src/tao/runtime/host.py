"""Workspace schedules and explicit IM routes for a single trusted workspace."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from time import time
from typing import Protocol
from uuid import uuid4

from ..ai.types import Message, Tool
from .delivery import Delivery, DeliveryStore, SQLiteDeliveryStore
from .schedule import TARGETS, Schedule, Target

type Deliver = Callable[[str, Message], Awaitable[str]]


class IMAdapter(Protocol):
    async def send(self, peer: str, text: str, *, idempotency_key: str) -> None: ...


def required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("nonempty string required")
    return value


class Host:
    def __init__(
        self,
        path=":memory:",
        *,
        store: DeliveryStore | None = None,
        adapters: Mapping[str, IMAdapter] | None = None,
        clock: Callable[[], float] = time,
    ):
        self.store = store if store is not None else SQLiteDeliveryStore(path)
        self.clock = clock
        self.adapters = dict(adapters or {})

    def close(self):
        self.store.close()

    def jobs(self) -> list[dict]:
        return self.store.jobs()

    def dispatch_due(self):
        return self.store.dispatch_due(self.clock())

    def schedule(
        self,
        *,
        target: Target = "new",
        destination: str | None = None,
        title: str,
        text: str,
        at: str | None = None,
        after_seconds: int | None = None,
        every_seconds: int = 0,
    ):
        now = self.clock()
        if (at is None) == (after_seconds is None):
            raise ValueError("choose at or after_seconds")
        if at is not None:
            stamp = datetime.fromisoformat(at)
            if stamp.tzinfo is None or stamp.timestamp() <= now:
                raise ValueError("expected future time with offset")
            due = stamp.timestamp()
        else:
            if type(after_seconds) is not int or not 1 <= after_seconds <= 31536000:
                raise ValueError("invalid delay")
            due = now + after_seconds
        if type(every_seconds) is not int or (
            every_seconds and not 60 <= every_seconds <= 31536000
        ):
            raise ValueError("invalid interval")
        item = Schedule(
            id=uuid4().hex,
            destination=destination,
            target=target,
            title=required(title),
            text=required(text),
            due=due,
            period=every_seconds,
        )
        self.store.add_schedule(item)
        return item.summary()

    def bind(self, channel, peer, session_id):
        if channel not in self.adapters:
            raise ValueError("unknown adapter")
        self.store.bind(required(channel), required(peer), required(session_id))

    def receive(self, channel: str, peer: str, event_id: str, text: str) -> bool:
        if channel not in self.adapters:
            raise ValueError("unknown adapter")
        target = self.store.target(channel, peer)
        key = hashlib.sha256(
            json.dumps([channel, peer, required(event_id)]).encode()
        ).hexdigest()
        return self.store.put(
            Delivery(
                id=key,
                kind="incoming",
                channel=channel,
                peer=peer,
                text=required(text),
                session=target,
                due=self.clock(),
            )
        )

    def send(self, session_id, *, channel, peer, text):
        if (
            channel not in self.adapters
            or self.store.target(channel, peer) != session_id
        ):
            raise PermissionError
        key = uuid4().hex
        self.store.put(
            Delivery(
                id=key,
                session=session_id,
                due=self.clock(),
                kind="outgoing",
                channel=channel,
                peer=peer,
                text=required(text),
            )
        )
        return {"queued": key}

    async def tick(self, deliver: Deliver) -> bool:
        self.dispatch_due()
        return await self.consume(deliver)

    async def consume(self, deliver):
        item = self.store.claim(self.clock())
        if item is None:
            return False
        reply = ""
        try:
            async with asyncio.timeout(240):
                if item.kind == "outgoing":
                    await self.adapters[item.channel].send(
                        item.peer, item.text, idempotency_key=item.id
                    )
                else:
                    reply = await deliver(
                        item.session,
                        Message(
                            role="user",
                            content=item.text,
                            source="schedule" if item.kind == "schedule" else "im",
                            source_id=item.id,
                        ),
                    )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Delivery %s failed (%s)", item.id, type(exc).__name__
            )
            self.store.settle(item, self.clock(), failed=True)
        else:
            self.store.settle(item, self.clock(), reply=reply)
        return True

    async def serve(self, deliver: Deliver):
        self.dispatch_due()

        async def produce():
            while True:
                await asyncio.sleep(1)
                self.dispatch_due()

        async with asyncio.TaskGroup() as group:
            group.create_task(produce())
            while True:
                progressed = await self.consume(deliver)
                await asyncio.sleep(0 if progressed else 1)

    def tools(self, session_id: Callable[[], str]) -> list[Tool]:
        def make(
            name, description, fn, properties=None, keys=(), *, read=False, routed=True
        ):
            async def execute(args, update):
                if routed:
                    return fn(required(session_id()), **args)
                return fn(**args)

            return Tool(
                name=name,
                description=description,
                parameters=dict(
                    type="object",
                    properties=properties or {},
                    required=list(keys),
                    additionalProperties=False,
                ),
                read_only=read,
                category="read" if read else "exec",
                execute=execute,
                sequential=not read,
            )

        def create(target="new", **args):
            destination = required(session_id()) if target == "this_session" else None
            return self.schedule(target=target, destination=destination, **args)

        string = dict(type="string", minLength=1, maxLength=256)
        text = dict(type="string", minLength=1, maxLength=16000)
        return [
            make(
                "schedule_create",
                "Schedule a workspace message. new creates a fresh conversation per occurrence, new_once reuses a dedicated one. Use this_session only for explicit follow-ups here. Specify ISO at with timezone or after_seconds.",
                create,
                dict(
                    title=string,
                    text=text,
                    at=string,
                    after_seconds=dict(type="integer", minimum=1, maximum=31536000),
                    every_seconds=dict(type="integer", minimum=60, maximum=31536000),
                    target=dict(type="string", enum=list(TARGETS)),
                ),
                ("title", "text"),
                routed=False,
            ),
            make(
                "schedule_list",
                "List active workspace schedules.",
                self.jobs,
                routed=False,
                read=True,
            ),
            make(
                "schedule_cancel",
                "Cancel an active workspace schedule.",
                lambda id: self.store.cancel(id),
                dict(id=string),
                ("id",),
                routed=False,
            ),
            make(
                "im_channels",
                "List channels and contacts bound to this session.",
                self.store.routes,
                read=True,
            ),
            make(
                "im_history",
                "Read the last 20 IM messages for this session.",
                self.store.history,
                read=True,
            ),
            make(
                "im_send",
                "Queue a message to a bound contact.",
                self.send,
                dict(channel=string, peer=string, text=text),
                ("channel", "peer", "text"),
            ),
        ]
