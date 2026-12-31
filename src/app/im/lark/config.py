"""飞书 / Lark 适配器配置与默认主机."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from agent.im import ImError

from .proxy import normalize_proxy_setting

type LarkPlatform = Literal["feishu", "lark"]

DEFAULT_BASE_URLS: dict[LarkPlatform, str] = {
    "feishu": "https://open.feishu.cn/open-apis/",
    "lark": "https://open.larksuite.com/open-apis/",
}


@dataclass(frozen=True, slots=True)
class LarkWsConfig:
    retry_times: int = 6
    retry_interval_ms: int = 5_000
    retry_lazy_ms: int = 60_000
    max_frame_bytes: int = 1024 * 1024
    max_frame_parts: int = 128
    max_pending_frames: int = 64
    max_pending_events: int = 64
    frame_timeout_ms: int = 30_000
    pong_timeout_ms: int = 30_000

    def __post_init__(self) -> None:
        if self.retry_times < 0:
            raise ImError("configuration", "lark.ws.retry_times 不能为负")
        for name in (
            "retry_interval_ms",
            "retry_lazy_ms",
            "max_frame_bytes",
            "max_frame_parts",
            "max_pending_frames",
            "max_pending_events",
            "frame_timeout_ms",
            "pong_timeout_ms",
        ):
            if getattr(self, name) < 1:
                raise ImError("configuration", f"lark.ws.{name} 必须大于 0")


@dataclass(frozen=True, slots=True)
class LarkConfig:
    app_id: str
    app_secret: str
    platform: LarkPlatform = "feishu"
    base_url: str | None = None
    card_streaming: bool = True
    callbacks: bool = True
    callback_answer_ms: int = 1_500
    allow_at_all: bool | None = None
    proxy: str = ""
    ws: LarkWsConfig = field(default_factory=LarkWsConfig)

    def __post_init__(self) -> None:
        if not self.app_id.strip():
            raise ImError("configuration", "lark.app_id 不能为空")
        if not self.app_secret.strip():
            raise ImError("configuration", "lark.app_secret 不能为空")
        if self.platform not in ("feishu", "lark"):
            raise ImError("configuration", f"未知 lark.platform: {self.platform}")
        if not 0 <= self.callback_answer_ms <= 2_500:
            raise ImError("configuration", "lark.callback_answer_ms 必须在 0 到 2500 之间")
        if self.base_url is not None and not self.base_url.startswith(("http://", "https://")):
            raise ImError("configuration", "lark.base_url 必须是 http(s) 地址")
        normalize_proxy_setting(self.proxy)

    @property
    def bot_id(self) -> str:
        return f"lark:{self.app_id}"


def resolve_base_url(config: LarkConfig) -> str:
    raw = config.base_url or DEFAULT_BASE_URLS[config.platform]
    return raw.rstrip("/") + "/"


__all__ = ("DEFAULT_BASE_URLS", "LarkConfig", "LarkPlatform", "LarkWsConfig", "resolve_base_url")
