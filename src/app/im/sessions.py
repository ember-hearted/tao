"""Hosted IM sessions, durable deliveries, generation reset and recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, cast, runtime_checkable

from agent.compaction import CompactionResult
from agent.im import ImError
from ai.message import JsonValue

from .config import ImConfig
from .model import (
    ImDelivery,
    ImMessage,
    ImSessionRecord,
    ImSessionSpec,
    StoredDelivery,
    StoredReset,
)
from .serial import WriteQueue, run_keyed
from .store import input_bytes


def _now_ms() -> int:
    return int(time.time() * 1000)


def _obj(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ImError("persistence", f"{what} 必须是对象")
    return cast(dict[str, JsonValue], value)


def session_id_of(key: str, generation: int) -> str:
    digest = hashlib.sha256(f"{key}#{generation}".encode()).hexdigest()[:32]
    return f"im-{digest}"


def delivery_message_id(session_id: str, delivery_id: str) -> str:
    digest = hashlib.sha256(f"{session_id}|{delivery_id}".encode()).hexdigest()[:32]
    return f"im-{digest}"


class ImSessionAgent(Protocol):
    @property
    def running(self) -> bool: ...

    def cancel(self) -> None: ...

    async def accept(self, message_id: str, delivery: ImDelivery) -> None: ...

    async def when_idle(self) -> None: ...

    async def compact(self) -> CompactionResult: ...


type DeliveryStart = Callable[[Callable[[], None]], Awaitable[None]]


@runtime_checkable
class QueuedSessionAgent(Protocol):
    """内存队列须在真正取得执行权时才确认投递。"""

    async def enqueue(
        self, message_id: str, delivery: ImDelivery, on_start: DeliveryStart
    ) -> None: ...


class ImAgentHost(Protocol):
    def live(self, session_id: str) -> ImSessionAgent | None: ...

    async def open(self, record: ImSessionRecord) -> ImSessionAgent: ...

    async def dispose(self, session_id: str) -> None: ...

    async def exists(self, session_id: str) -> bool: ...

    async def has_message(self, session_id: str, message_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class ImSessionFilter:
    owner: str | None = None
    chat: str | None = None
    parent: str | None = None


class ImSessionHost:
    def __init__(
        self,
        root: str | Path,
        *,
        agents: ImAgentHost,
        allow_delivery: Callable[[ImSessionRecord, ImDelivery], bool] | None = None,
        config: ImConfig,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self.root = Path(root)
        self.path = self.root / "sessions.json"
        self.agents = agents
        self._allow_delivery = allow_delivery
        self.config = config
        self._clock = clock
        self._records: dict[str, ImSessionRecord] = {}
        self._ids: dict[str, str] = {}
        self._deliveries: dict[str, StoredDelivery] = {}
        self._resets: dict[str, StoredReset] = {}
        self._retired: set[str] = set()
        self._triggers: dict[str, ImMessage] = {}
        self._chains: dict[str, asyncio.Future[None]] = {}
        self._writes = WriteQueue()
        self._recovering: asyncio.Task[None] | None = None
        self._ephemeral_tasks: set[asyncio.Task[None]] = set()
        self._held = False
        self._disposed = False
        self._created_listeners: list[Callable[[ImSessionRecord], None]] = []
        self._reset_listeners: list[Callable[[ImSessionRecord, str], None]] = []

    async def start(self) -> None:
        if self._disposed:
            self._held = False
        self._disposed = False
        self.root.mkdir(parents=True, exist_ok=True)
        self._records.clear()
        self._ids.clear()
        self._deliveries.clear()
        self._resets.clear()
        self._retired.clear()
        self._triggers.clear()
        if self.path.exists():
            self._load()
        self.retry()

    def _load(self) -> None:
        try:
            raw: JsonValue = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ImError("persistence", f"读不了 IM 会话库 {self.path}: {error}") from error
        data = _obj(raw, "sessions_store")
        sessions_raw = data.get("sessions")
        if isinstance(sessions_raw, dict):
            for key, value in cast(dict[str, JsonValue], sessions_raw).items():
                record = ImSessionRecord.from_payload(value)
                self._records[key] = record
                self._ids[record.session_id] = key
                for generation in range(record.generation):
                    self._retired.add(session_id_of(record.key, generation))
        deliveries_raw = data.get("deliveries")
        if isinstance(deliveries_raw, dict):
            for key, value in cast(dict[str, JsonValue], deliveries_raw).items():
                self._deliveries[key] = StoredDelivery.from_payload(value)
        resets_raw = data.get("resets")
        if isinstance(resets_raw, dict):
            for key, value in cast(dict[str, JsonValue], resets_raw).items():
                self._resets[key] = StoredReset.from_payload(value)

    def _snapshot(self) -> dict[str, JsonValue]:
        return {
            "version": 1,
            "sessions": {key: record.to_payload() for key, record in sorted(self._records.items())},
            "deliveries": {
                key: delivery.to_payload() for key, delivery in self._deliveries.items()
            },
            "resets": {key: reset.to_payload() for key, reset in sorted(self._resets.items())},
        }

    def _persist(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(
            json.dumps(self._snapshot(), ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    def hold(self) -> None:
        self._held = True

    def release(self) -> None:
        if not self._held or self._disposed:
            return
        self._held = False
        self.retry()

    def retry(self) -> None:
        if self._disposed or self._held or self._recovering is not None:
            return
        self._recovering = asyncio.create_task(self._recover(), name="tao-im-session-recover")

    async def when_recovered(self) -> None:
        task = self._recovering
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def dispose(self) -> None:
        self._disposed = True
        self._held = True
        await self.when_recovered()
        await asyncio.gather(*self._chains.values(), return_exceptions=True)
        await self._writes.drain()
        self._records.clear()
        self._ids.clear()
        self._deliveries.clear()
        self._resets.clear()
        self._retired.clear()
        self._triggers.clear()

    def add_created_listener(
        self,
        listener: Callable[[ImSessionRecord], None],
    ) -> Callable[[], None]:
        self._created_listeners.append(listener)

        def remove() -> None:
            if listener in self._created_listeners:
                self._created_listeners.remove(listener)

        return remove

    def add_reset_listener(
        self,
        listener: Callable[[ImSessionRecord, str], None],
    ) -> Callable[[], None]:
        self._reset_listeners.append(listener)

        def remove() -> None:
            if listener in self._reset_listeners:
                self._reset_listeners.remove(listener)

        return remove

    def hosted(self, session_id: str) -> ImSessionRecord | None:
        key = self._ids.get(session_id)
        return None if key is None else self._records.get(key)

    def trigger(self, session_id: str) -> ImMessage | None:
        return self._triggers.get(session_id)

    def admitted_trigger(self, session_id: str, message_id: str) -> ImMessage | None:
        """旧会话的投递标记只有 message_id, 从已接收的收据恢复触发消息。"""
        for stored in self._deliveries.values():
            if stored.session != session_id or not stored.admitted:
                continue
            delivery = stored.delivery
            if delivery_message_id(session_id, delivery.id) == message_id:
                return delivery.trigger or (delivery.messages[-1] if delivery.messages else None)
        return None

    def pending_deliveries(self, session_id: str | None = None) -> int:
        return sum(
            1
            for stored in self._deliveries.values()
            if not stored.admitted and (session_id is None or stored.session == session_id)
        )

    async def ensure(self, spec: ImSessionSpec) -> ImSessionRecord:
        if not spec.key.strip() or not spec.owner.strip():
            raise ImError("configuration", "IM session 需要非空的 key 与 owner")
        created = False
        record: ImSessionRecord | None = None

        async def operation() -> ImSessionRecord:
            nonlocal created, record
            known = self._records.get(spec.key)
            if known is not None:
                if known.owner != spec.owner:
                    raise ImError(
                        "ownership",
                        f"IM session {spec.key} belongs to {known.owner}, not {spec.owner}",
                    )
                updated = ImSessionRecord(
                    key=spec.key,
                    owner=spec.owner,
                    composition=spec.composition,
                    chat=spec.chat,
                    output=spec.output,
                    parent=spec.parent,
                    ephemeral=spec.ephemeral,
                    meta=spec.meta,
                    session_id=known.session_id,
                    generation=known.generation,
                    created_at=known.created_at,
                    last_active_at=known.last_active_at,
                )
                self._records[spec.key] = updated
                self._persist()
                record = updated
                return updated
            session_id = session_id_of(spec.key, 0)
            if await self.agents.exists(session_id):
                raise ImError(
                    "ownership",
                    f"Session {session_id} already exists outside the IM store",
                )
            now = self._clock()
            fresh = ImSessionRecord(
                key=spec.key,
                owner=spec.owner,
                composition=spec.composition,
                chat=spec.chat,
                output=spec.output,
                parent=spec.parent,
                ephemeral=spec.ephemeral,
                meta=spec.meta,
                session_id=session_id,
                generation=0,
                created_at=now,
                last_active_at=now,
            )
            self._records[spec.key] = fresh
            self._ids[session_id] = spec.key
            self._persist()
            created = True
            record = fresh
            return fresh

        result = await self._writes.run(operation)
        if created and record is not None:
            for listener in list(self._created_listeners):
                listener(record)
        return result

    def get(self, key_or_id: str) -> ImSessionRecord | None:
        direct = self._records.get(key_or_id)
        if direct is not None:
            return direct
        return self.hosted(key_or_id)

    def list(self, filter: ImSessionFilter | None = None) -> list[ImSessionRecord]:
        data = filter or ImSessionFilter()
        records = [
            record
            for record in self._records.values()
            if (data.owner is None or record.owner == data.owner)
            and (data.parent is None or record.parent == data.parent)
            and (data.chat is None or record.chat == data.chat)
        ]
        return records

    def for_chat(self, chat: str) -> list[ImSessionRecord]:
        return self.list(ImSessionFilter(chat=chat))

    def delivered_to(self, key: str, delivery_id: str) -> str | None:
        current = self._records.get(key)
        if current is None:
            return None
        for generation in range(current.generation, -1, -1):
            session_id = session_id_of(key, generation)
            stored = self._deliveries.get(f"{session_id}|{delivery_id}")
            if stored is not None and stored.admitted:
                return session_id
        return None

    async def deliver(self, target: str, delivery: ImDelivery) -> None:
        record = self._resolve(target)
        if self._held:
            raise ImError("unavailable", "IM session delivery is on hold")
        record_key = f"{record.session_id}|{delivery.id}"
        known = self._deliveries.get(record_key)
        if known is not None:
            if not known.admitted:
                await self.admit(known.session, record_key)
                if record_key not in self._deliveries:
                    raise ImError(
                        "unavailable",
                        f"IM delivery {delivery.id} was discarded by a session reset",
                    )
            return
        payload: JsonValue = cast(JsonValue, delivery.to_payload())
        if input_bytes(payload) > self.config.max_input_bytes:
            raise ImError(
                "capacity",
                "IM delivery exceeds the configured byte limit",
                permanent=True,
            )
        stored = StoredDelivery(
            session=record.session_id,
            delivery=delivery,
            created_at=self._clock(),
            admitted=False,
        )

        async def record_intent() -> None:
            if self.hosted(record.session_id) is None:
                raise ImError(
                    "unavailable",
                    f"IM delivery {delivery.id} was discarded by a session reset",
                )
            if record_key not in self._deliveries:
                self._deliveries[record_key] = stored
                self._persist()

        await self._writes.run(record_intent)
        await self.admit(record.session_id, record_key, fresh=True)
        if record_key not in self._deliveries:
            raise ImError(
                "unavailable",
                f"IM delivery {delivery.id} was discarded by a session reset",
            )

    async def reset(
        self,
        key: str,
        reason: str,
        *,
        operation_id: str | None = None,
        expected_generation: int | None = None,
    ) -> str | None:
        receipt_key = None if operation_id is None else f"{key}|{operation_id}"
        known = self._records.get(key)
        if known is None:
            return None if receipt_key is None else self._reset_replaced(receipt_key)
        if receipt_key is not None:
            recorded = self._resets.get(receipt_key)
            if recorded is not None and known.generation > recorded.from_generation:
                return recorded.replaced

        async def operation() -> tuple[str | None, ImSessionRecord | None, ImSessionRecord | None]:
            current = self._resolve(key)
            recorded = None if receipt_key is None else self._resets.get(receipt_key)
            if recorded is not None:
                if current.generation > recorded.from_generation:
                    return recorded.replaced, None, None
            elif expected_generation is not None and current.generation != expected_generation:
                return None, None, None
            agent = self.agents.live(current.session_id)
            if agent is not None and agent.running:
                agent.cancel()
            await self.agents.dispose(current.session_id)
            return await self._advance_under_lock(key, receipt_key)

        replaced, old, fresh = await run_keyed(self._chains, key, operation)
        if old is not None and fresh is not None:
            for listener in list(self._reset_listeners):
                listener(old, reason)
            for listener in list(self._created_listeners):
                listener(fresh)
        return replaced

    async def _advance_under_lock(
        self,
        key: str,
        receipt_key: str | None,
    ) -> tuple[str | None, ImSessionRecord | None, ImSessionRecord | None]:
        old: ImSessionRecord | None = None
        fresh: ImSessionRecord | None = None
        replaced: str | None = None

        async def operation() -> None:
            nonlocal old, fresh, replaced
            latest = self._resolve(key)
            now = self._clock()
            if receipt_key is not None and receipt_key not in self._resets:
                self._resets[receipt_key] = StoredReset(
                    replaced=latest.session_id,
                    from_generation=latest.generation,
                    created_at=now,
                )
            undelivered = [
                delivery_key
                for delivery_key, stored in self._deliveries.items()
                if stored.session == latest.session_id and not stored.admitted
            ]
            for delivery_key in undelivered:
                self._deliveries.pop(delivery_key, None)
            generation = latest.generation + 1
            session_id = session_id_of(latest.key, generation)
            fresh = replace(
                latest,
                session_id=session_id,
                generation=generation,
                created_at=now,
                last_active_at=now,
            )
            old = latest
            replaced = latest.session_id
            self._records[latest.key] = fresh
            self._ids.pop(latest.session_id, None)
            self._ids[fresh.session_id] = latest.key
            self._retired.add(latest.session_id)
            self._triggers.pop(latest.session_id, None)
            self._persist()

        await self._writes.run(operation)
        return replaced, old, fresh

    async def set_chat(self, target: str, chat: str | None) -> ImSessionRecord:
        async def operation() -> ImSessionRecord:
            current = self._resolve(target)
            updated = replace(current, chat=chat)
            self._records[current.key] = updated
            self._persist()
            return updated

        return await self._writes.run(operation)

    async def agent(self, target: str) -> ImSessionAgent:
        if target in self._retired:
            raise ImError("unavailable", f"IM session {target} was replaced by a reset")
        initial = self._resolve(target)

        async def operation() -> ImSessionAgent:
            current = self._resolve(initial.key)
            if target != initial.key and current.session_id != target:
                raise ImError("unavailable", f"IM session {target} was replaced by a reset")
            if self._has_pending_reset(current.session_id):
                raise ImError(
                    "unavailable",
                    f"IM session {current.session_id} has an uncommitted reset",
                )
            return await self.agents.open(current)

        return await run_keyed(self._chains, initial.key, operation)

    def of(self, session_id: str) -> ImSessionRecord | None:
        return self.hosted(session_id)

    async def stop(self, target: str) -> bool:
        record = self._resolve(target)
        agent = self.agents.live(record.session_id)
        if agent is None or not agent.running:
            return False
        agent.cancel()
        return True

    async def compact(self, target: str) -> CompactionResult:
        record = self._resolve(target)
        agent = await self.agent(record.session_id)
        return await agent.compact()

    async def admit(
        self,
        session_id: str,
        record_key: str,
        *,
        fresh: bool = False,
    ) -> None:
        record = self.hosted(session_id)
        serial_key = session_id if record is None else record.key

        async def operation() -> None:
            stored = self._deliveries.get(record_key)
            if stored is None or stored.admitted:
                return
            current = self.hosted(session_id)
            if current is None:
                if session_id in self._retired:
                    await self._discard(record_key)
                raise ImError(
                    "unavailable",
                    f"IM session {session_id} of delivery {record_key} is no longer hosted",
                )
            if self._has_pending_reset(session_id):
                raise ImError(
                    "unavailable",
                    f"IM session {session_id} has an uncommitted reset; delivery remains pending",
                )
            delivery = stored.delivery

            def check_access(record: ImSessionRecord) -> None:
                if self._allow_delivery is not None and not self._allow_delivery(record, delivery):
                    raise ImError("unavailable", "发送人、聊天或配置与当前 IM 来源不符")

            check_access(current)
            agent = await self.agents.open(current)
            message_id = delivery_message_id(session_id, delivery.id)

            def mark(write_marker: Callable[[], None] | None) -> None:
                latest = self._resolve(session_id)
                check_access(latest)
                if self._deliveries.get(record_key) is not stored:
                    raise ImError("unavailable", "IM delivery is no longer pending")
                self._deliveries[record_key] = replace(stored, admitted=True)
                self._records[latest.key] = replace(latest, last_active_at=self._clock())
                persisted = False
                try:
                    self._persist()
                    persisted = True
                    if write_marker is not None:
                        write_marker()
                except Exception:
                    self._deliveries[record_key] = stored
                    self._records[latest.key] = latest
                    if persisted:
                        self._persist()
                    raise
                if delivery.mode != "inject":
                    trigger = delivery.trigger or (
                        delivery.messages[-1] if delivery.messages else None
                    )
                    if trigger is not None:
                        self._triggers[session_id] = trigger

            async def on_start(write_marker: Callable[[], None] | None = None) -> None:
                async def commit() -> None:
                    mark(write_marker)

                await self._writes.run(commit)

            if not fresh and await self.agents.has_message(session_id, message_id):
                await on_start()
            elif isinstance(agent, QueuedSessionAgent):
                await agent.enqueue(message_id, delivery, on_start)
            else:
                await agent.accept(message_id, delivery)
                await on_start()
            if current.ephemeral and delivery.mode != "inject":
                task = asyncio.create_task(
                    self._dispose_when_idle(session_id, agent),
                    name=f"tao-im-ephemeral-{session_id}",
                )
                self._ephemeral_tasks.add(task)
                task.add_done_callback(self._ephemeral_tasks.discard)

        await run_keyed(self._chains, serial_key, operation)

    async def _dispose_when_idle(self, session_id: str, agent: ImSessionAgent) -> None:
        try:
            await agent.when_idle()
            await self.agents.dispose(session_id)
        except Exception:
            logging.getLogger(__name__).warning(
                "IM ephemeral session %s could not be disposed",
                session_id,
            )

    async def _discard(self, record_key: str) -> None:
        async def operation() -> None:
            self._deliveries.pop(record_key, None)
            self._persist()

        await self._writes.run(operation)

    async def _recover(self) -> None:
        try:
            blocked: set[str] = set()
            for receipt_key, stored in list(self._resets.items()):
                current = self.hosted(stored.replaced)
                if current is None:
                    continue
                operation_id = (
                    receipt_key[len(current.key) + 1 :]
                    if receipt_key.startswith(current.key + "|")
                    else receipt_key
                )
                try:
                    await self.reset(
                        current.key,
                        "recover",
                        operation_id=operation_id,
                    )
                except Exception as error:
                    blocked.add(stored.replaced)
                    logging.getLogger(__name__).warning(
                        "IM reset %s remains pending: %s",
                        receipt_key,
                        error,
                    )
                if self._held:
                    return
            for delivery_key, stored in sorted(
                self._deliveries.items(), key=lambda item: item[1].created_at
            ):
                if stored.admitted or stored.session in blocked:
                    continue
                try:
                    await self.admit(stored.session, delivery_key)
                except Exception as error:
                    logging.getLogger(__name__).warning(
                        "IM delivery %s remains pending: %s",
                        delivery_key,
                        error,
                    )
                if self._held:
                    return
            cutoff = self._clock() - self.config.retention_ms
            expired_deliveries = [
                key
                for key, stored in self._deliveries.items()
                if stored.admitted and stored.created_at < cutoff
            ]
            expired_resets = [
                key
                for key, stored in self._resets.items()
                if self.hosted(stored.replaced) is None and stored.created_at < cutoff
            ]
            if expired_deliveries or expired_resets:

                async def operation() -> None:
                    for key in expired_deliveries:
                        self._deliveries.pop(key, None)
                    for key in expired_resets:
                        self._resets.pop(key, None)
                    self._persist()

                await self._writes.run(operation)
        finally:
            self._recovering = None

    def _resolve(self, target: str) -> ImSessionRecord:
        record = self.get(target)
        if record is None:
            raise ImError("access", f"No IM session {target} is hosted")
        return record

    def _has_pending_reset(self, session_id: str) -> bool:
        return any(stored.replaced == session_id for stored in self._resets.values())

    def _reset_replaced(self, receipt_key: str) -> str | None:
        stored = self._resets.get(receipt_key)
        return None if stored is None else stored.replaced


__all__ = (
    "ImAgentHost",
    "ImDelivery",
    "ImSessionAgent",
    "ImSessionFilter",
    "ImSessionHost",
    "delivery_message_id",
    "session_id_of",
)
