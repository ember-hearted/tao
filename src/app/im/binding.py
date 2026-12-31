"""`source.bind = "first"`: 首个发消息的人自动写进 `source.users`."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

from ai.message import JsonValue

from .model import ImSourceConfig
from .sources import ImSourceRegistry

BIND_MODES = ("off", "first")


def _stderr_notice(text: str) -> None:
    sys.stderr.write(f"{text}\n")
    sys.stderr.flush()


def write_source_users(config_path: Path, users: tuple[str, ...]) -> None:
    """只改 `source.users`, 其余字段原样保留; 保持 0600 写回."""
    raw = cast(JsonValue, json.loads(config_path.read_text(encoding="utf-8-sig")))
    if not isinstance(raw, dict):
        raise ValueError(f"IM 配置不是 JSON 对象: {config_path}")
    data = cast(dict[str, JsonValue], raw)
    source = data.get("source")
    if not isinstance(source, dict):
        raise ValueError(f"IM 配置缺少 source 段: {config_path}")
    cast(dict[str, JsonValue], source)["users"] = list(users)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = config_path.with_name(config_path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, config_path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


class ImFirstBind:
    """白名单为空时, 把第一条消息的发送者绑定为唯一放行者.

    claim 是同步的, 同一时刻到达的两条消息只有一条能绑上.
    """

    def __init__(
        self,
        *,
        source: ImSourceConfig,
        registry: ImSourceRegistry,
        config_path: Path,
        notify: Callable[[str], None] = _stderr_notice,
    ) -> None:
        self._source = source
        self._registry = registry
        self._config_path = config_path
        self._notify = notify
        self._armed = True

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def source(self) -> ImSourceConfig:
        return self._source

    def start_notice(self) -> None:
        self._notify(
            f"source.bind=first 且白名单为空: 第一条消息的发送者会被写进 "
            f"{self._config_path} 的 source.users, 之后只认这个 ID"
        )

    def claim(self, user_id: str) -> tuple[str, ...] | None:
        if not self._armed or not user_id:
            return None
        self._armed = False
        users = (*self._source.users, user_id)
        self._source = replace(self._source, users=users)
        self._registry.replace(self._source)
        return users

    async def bind(self, user_id: str) -> None:
        users = self.claim(user_id)
        if users is None:
            return
        try:
            await asyncio.to_thread(write_source_users, self._config_path, users)
        except (OSError, ValueError) as error:
            self._notify(f"已绑定 {user_id}, 但写不进 {self._config_path}: {error}")
            return
        self._notify(f"已绑定 {user_id} 到 {self._config_path}; 之后只认 {', '.join(users)}")


__all__ = ("BIND_MODES", "ImFirstBind", "write_source_users")
