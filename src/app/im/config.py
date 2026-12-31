"""IM host 的运行上限与默认值."""

from __future__ import annotations

from dataclasses import dataclass

from agent.im import ImError


@dataclass(frozen=True, slots=True)
class ImConfig:
    retention_ms: int = 30 * 86_400_000
    max_records: int = 10_000
    max_input_bytes: int = 262_144
    retry_interval_ms: int = 5_000
    platform_timeout_ms: int = 30_000
    composition_warn_ms: int = 30_000
    source_wait_ms: int = 60_000

    def __post_init__(self) -> None:
        if self.retention_ms < 3_600_000:
            raise ImError("configuration", "retention_ms 不能小于 3600000")
        for name in (
            "max_records",
            "max_input_bytes",
            "retry_interval_ms",
            "platform_timeout_ms",
            "composition_warn_ms",
        ):
            if getattr(self, name) < 1:
                raise ImError("configuration", f"{name} 必须大于 0")
        if self.source_wait_ms < 0:
            raise ImError("configuration", "source_wait_ms 不能为负")


__all__ = ("ImConfig",)
