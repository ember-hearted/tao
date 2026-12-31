"""Durable idempotent send receipts and message-to-session attribution."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from agent.im import ImError
from ai.message import JsonValue

from .config import ImConfig
from .model import ImReceipt, ImReceiptStatus
from .serial import WriteQueue


def _now_ms() -> int:
    return int(time.time() * 1000)


def receipt_operation_id(session_id: str, tool_call_id: str) -> str:
    raw = f"{session_id}\u0000{tool_call_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ImAttribution:
    session: str
    chat: str


class ImReceiptStore:
    def __init__(
        self,
        root: str | Path,
        *,
        config: ImConfig,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self.root = Path(root)
        self.path = self.root / "receipts.json"
        self.config = config
        self._clock = clock
        self._receipts: dict[str, ImReceipt] = {}
        self._attribution: dict[str, ImAttribution] = {}
        self._writes = WriteQueue()
        self._open = False

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._receipts.clear()
        self._attribution.clear()
        if self.path.exists():
            self._load()
        self._open = True

    async def dispose(self) -> None:
        self._open = False
        await self._writes.drain()
        self._receipts.clear()
        self._attribution.clear()

    def _load(self) -> None:
        try:
            raw: JsonValue = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ImError("persistence", f"读不了 IM 回执库 {self.path}: {error}") from error
        if not isinstance(raw, dict):
            raise ImError("persistence", "IM 回执库顶层必须是对象")
        data = cast(dict[str, JsonValue], raw)
        receipts_raw = data.get("receipts")
        if isinstance(receipts_raw, dict):
            for operation_id, value in cast(dict[str, JsonValue], receipts_raw).items():
                receipt = ImReceipt.from_payload(operation_id, value)
                self._index(receipt)

    def _snapshot(self) -> dict[str, JsonValue]:
        return {
            "version": 1,
            "receipts": {
                key: receipt.to_payload() for key, receipt in sorted(self._receipts.items())
            },
        }

    def _persist(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(
            json.dumps(self._snapshot(), ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    def _require_open(self) -> None:
        if not self._open:
            raise ImError("unavailable", "IM 回执库未打开")

    def _index(self, receipt: ImReceipt) -> None:
        self._receipts[receipt.operation_id] = receipt
        if receipt.message is not None and receipt.session is not None:
            self._attribution[receipt.message] = ImAttribution(
                session=receipt.session,
                chat=receipt.chat,
            )

    def _forget(self, operation_id: str) -> None:
        receipt = self._receipts.pop(operation_id, None)
        if receipt is not None and receipt.message is not None:
            self._attribution.pop(receipt.message, None)

    def get(self, operation_id: str) -> ImReceipt | None:
        return self._receipts.get(operation_id)

    def attribution(self, message_key: str) -> ImAttribution | None:
        return self._attribution.get(message_key)

    async def begin(
        self,
        operation_id: str,
        *,
        chat: str,
        digest: str,
        session: str | None = None,
    ) -> ImReceipt:
        self._require_open()

        async def operation() -> ImReceipt:
            known = self._receipts.get(operation_id)
            if known is not None:
                if known.digest != digest or known.chat != chat or known.session != session:
                    raise ImError(
                        "conflict",
                        f"IM operation {operation_id} already describes a different publication",
                    )
                return known
            while len(self._receipts) >= self.config.max_records:
                candidates = [
                    (key, receipt)
                    for key, receipt in self._receipts.items()
                    if receipt.status != "pending"
                ]
                if not candidates:
                    raise ImError(
                        "capacity",
                        "IM receipts are full of unresolved operations",
                    )
                victim_key, _ = min(candidates, key=lambda item: item[1].created_at)
                self._forget(victim_key)
            receipt = ImReceipt(
                operation_id=operation_id,
                chat=chat,
                digest=digest,
                status="pending",
                created_at=self._clock(),
                session=session,
            )
            self._index(receipt)
            self._persist()
            return receipt

        return await self._writes.run(operation)

    async def complete(
        self,
        operation_id: str,
        status: ImReceiptStatus,
        *,
        message: str | None = None,
        error: str | None = None,
    ) -> ImReceipt:
        self._require_open()
        if status == "pending":
            raise ImError("configuration", "complete 需要终态回执")

        async def operation() -> ImReceipt:
            current = self._receipts.get(operation_id)
            if current is None:
                raise ImError("persistence", f"IM receipt {operation_id} is not recorded")
            updated = ImReceipt(
                operation_id=operation_id,
                chat=current.chat,
                digest=current.digest,
                status=status,
                created_at=current.created_at,
                session=current.session,
                message=message if message is not None else current.message,
                error=error,
            )
            if current.message is not None and current.message != updated.message:
                self._attribution.pop(current.message, None)
            self._index(updated)
            self._persist()
            return updated

        return await self._writes.run(operation)

    async def sweep(self, now: int) -> None:
        self._require_open()
        cutoff = now - self.config.retention_ms

        async def operation() -> None:
            expired = [
                operation_id
                for operation_id, receipt in self._receipts.items()
                if receipt.status != "pending" and receipt.created_at < cutoff
            ]
            if not expired:
                return
            for operation_id in expired:
                self._forget(operation_id)
            self._persist()

        await self._writes.run(operation)


__all__ = ("ImAttribution", "ImReceiptStore", "receipt_operation_id")
