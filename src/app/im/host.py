"""Platform-neutral IM host facade: store, sources, intake, sessions, activity and receipts."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from .activity import ImActivityTracker
from .config import ImConfig
from .dispatcher import allows_delivery
from .intake import ImIntake
from .model import ImSourceConfig
from .receipts import ImReceiptStore
from .sessions import ImAgentHost, ImSessionHost
from .sources import ImSourceRegistry
from .store import ImStore


def _now_ms() -> int:
    return int(time.time() * 1000)


class _SourceHost:
    def __init__(self) -> None:
        self.changed: Callable[[], None] | None = None

    def validate_source(self, source: ImSourceConfig) -> None:
        del source

    def source_changed(self, source: ImSourceConfig, present: bool) -> None:
        del source, present
        if self.changed is not None:
            self.changed()


class ImHost:
    def __init__(
        self,
        root: str | Path,
        *,
        agents: ImAgentHost,
        config: ImConfig | None = None,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self.root = Path(root)
        self.config = config or ImConfig()
        self._clock = clock
        self.store = ImStore(
            root,
            max_records=self.config.max_records,
            retention_ms=self.config.retention_ms,
            clock=clock,
        )
        source_host = _SourceHost()
        self.sources = ImSourceRegistry(self.config.source_wait_ms, source_host)
        self.intake = ImIntake(self.config, self.store, self.sources, clock=clock)
        source_host.changed = self.intake.pump
        self.sessions = ImSessionHost(
            root,
            agents=agents,
            allow_delivery=lambda record, delivery: allows_delivery(self.sources, record, delivery),
            config=self.config,
            clock=clock,
        )
        self.activity = ImActivityTracker(self.sessions, clock=clock)
        self.receipts = ImReceiptStore(root, config=self.config, clock=clock)
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        await self.store.start()
        await self.receipts.start()
        self.sources.start(self._clock())
        await self.sessions.start()
        self._started = True
        self.intake.pump()

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        await self.intake.dispose()
        await self.sessions.dispose()
        await self.receipts.dispose()
        await self.store.dispose()


__all__ = ("ImHost",)
