"""`tao im` 配置文件加载与校验."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from agent.im import ImError
from ai.message import JsonValue

from .config import ImConfig
from .lark.config import LarkConfig, LarkWsConfig
from .model import (
    DEFAULT_DISPATCHER_PROMPT,
    ImSourceConfig,
    ImSourceDispatch,
    ImToolRestriction,
)

_TOP_KEYS = frozenset({"lark", "host", "source"})
_LARK_KEYS = frozenset(
    {
        "platform",
        "app_id",
        "app_secret",
        "base_url",
        "card_streaming",
        "callbacks",
        "callback_answer_ms",
        "allow_at_all",
        "proxy",
        "ws",
    }
)
_WS_KEYS = frozenset(
    {
        "retry_times",
        "retry_interval_ms",
        "retry_lazy_ms",
        "max_frame_bytes",
        "max_frame_parts",
        "max_pending_frames",
        "max_pending_events",
        "frame_timeout_ms",
        "pong_timeout_ms",
    }
)
_HOST_KEYS = frozenset(
    {
        "retention_ms",
        "max_records",
        "max_input_bytes",
        "retry_interval_ms",
        "platform_timeout_ms",
        "composition_warn_ms",
        "source_wait_ms",
    }
)
_SOURCE_KEYS = frozenset(
    {"id", "bot", "chats", "users", "writable", "store", "dispatch", "bind", "lead_users"}
)
_DISPATCH_KEYS = frozenset(
    {
        "agent_preset",
        "provider",
        "model",
        "cwd",
        "output",
        "delivery",
        "restrict",
        "prompt",
    }
)
_RESTRICT_KEYS = frozenset({"allow", "deny"})
DEFAULT_BIND = "first"


@dataclass(frozen=True, slots=True)
class ImEntryDefaults:
    agent_preset: str = "default"
    provider: str = ""
    model: str = ""
    cwd: str = "."


@dataclass(frozen=True, slots=True)
class ImEntryConfig:
    lark: LarkConfig
    source: ImSourceConfig
    host: ImConfig = field(default_factory=ImConfig)
    bind: str = DEFAULT_BIND


def _object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ValueError(f"{what} 必须是 JSON 对象")
    return cast(dict[str, JsonValue], value)


def _keys(value: Mapping[str, JsonValue], allowed: frozenset[str], what: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{what} 包含未知字段: {', '.join(unknown)}")


def _string(value: Mapping[str, JsonValue], key: str, what: str) -> str:
    raw = value.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what}.{key} 必须是非空字符串")
    return raw.strip()


def _optional_string(
    value: Mapping[str, JsonValue],
    key: str,
    what: str,
) -> str | None:
    raw = value.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{what}.{key} 必须是字符串")
    return raw


def _field_or_default(
    value: Mapping[str, JsonValue],
    key: str,
    what: str,
    default: str,
) -> str:
    raw = value.get(key)
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what}.{key} 必须是非空字符串")
    return raw.strip()


def _optional_bool(
    value: Mapping[str, JsonValue],
    key: str,
    what: str,
    default: bool,
) -> bool:
    raw = value.get(key, default)
    if not isinstance(raw, bool):
        raise ValueError(f"{what}.{key} 必须是布尔值")
    return raw


def _optional_int(
    value: Mapping[str, JsonValue],
    key: str,
    what: str,
    default: int,
) -> int:
    raw = value.get(key, default)
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise ValueError(f"{what}.{key} 必须是整数")
    return raw


def _string_list(value: Mapping[str, JsonValue], key: str, what: str) -> tuple[str, ...]:
    raw = value.get(key)
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{what}.{key} 必须是字符串列表")
    items: list[str] = []
    for item in cast(list[JsonValue], raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{what}.{key} 只能包含非空字符串")
        items.append(item.strip())
    return tuple(items)


def _parse_ws(value: JsonValue) -> LarkWsConfig:
    data = _object(value, "lark.ws")
    _keys(data, _WS_KEYS, "lark.ws")
    defaults = LarkWsConfig()
    return LarkWsConfig(
        retry_times=_optional_int(data, "retry_times", "lark.ws", defaults.retry_times),
        retry_interval_ms=_optional_int(
            data,
            "retry_interval_ms",
            "lark.ws",
            defaults.retry_interval_ms,
        ),
        retry_lazy_ms=_optional_int(
            data,
            "retry_lazy_ms",
            "lark.ws",
            defaults.retry_lazy_ms,
        ),
        max_frame_bytes=_optional_int(
            data,
            "max_frame_bytes",
            "lark.ws",
            defaults.max_frame_bytes,
        ),
        max_frame_parts=_optional_int(
            data,
            "max_frame_parts",
            "lark.ws",
            defaults.max_frame_parts,
        ),
        max_pending_frames=_optional_int(
            data,
            "max_pending_frames",
            "lark.ws",
            defaults.max_pending_frames,
        ),
        max_pending_events=_optional_int(
            data,
            "max_pending_events",
            "lark.ws",
            defaults.max_pending_events,
        ),
        frame_timeout_ms=_optional_int(
            data,
            "frame_timeout_ms",
            "lark.ws",
            defaults.frame_timeout_ms,
        ),
        pong_timeout_ms=_optional_int(
            data,
            "pong_timeout_ms",
            "lark.ws",
            defaults.pong_timeout_ms,
        ),
    )


def _parse_lark(value: JsonValue) -> LarkConfig:
    data = _object(value, "lark")
    _keys(data, _LARK_KEYS, "lark")
    platform_raw = _field_or_default(data, "platform", "lark", "feishu")
    if platform_raw not in ("feishu", "lark"):
        raise ValueError("lark.platform 只能是 feishu 或 lark")
    raw_allow = data.get("allow_at_all")
    if raw_allow is not None and not isinstance(raw_allow, bool):
        raise ValueError("lark.allow_at_all 必须是布尔值或 null")
    raw_proxy = data.get("proxy", "")
    if not isinstance(raw_proxy, str):
        raise ValueError("lark.proxy 必须是字符串")
    ws_raw = data.get("ws")
    ws = LarkWsConfig() if ws_raw is None else _parse_ws(ws_raw)
    return LarkConfig(
        app_id=_string(data, "app_id", "lark"),
        app_secret=_string(data, "app_secret", "lark"),
        platform=platform_raw,
        base_url=_optional_string(data, "base_url", "lark"),
        card_streaming=_optional_bool(data, "card_streaming", "lark", True),
        callbacks=_optional_bool(data, "callbacks", "lark", True),
        callback_answer_ms=_optional_int(
            data,
            "callback_answer_ms",
            "lark",
            1_500,
        ),
        allow_at_all=raw_allow,
        proxy=raw_proxy.strip(),
        ws=ws,
    )


def _parse_host(value: JsonValue) -> ImConfig:
    data = _object(value, "host")
    _keys(data, _HOST_KEYS, "host")
    defaults = ImConfig()
    return ImConfig(
        retention_ms=_optional_int(
            data,
            "retention_ms",
            "host",
            defaults.retention_ms,
        ),
        max_records=_optional_int(data, "max_records", "host", defaults.max_records),
        max_input_bytes=_optional_int(
            data,
            "max_input_bytes",
            "host",
            defaults.max_input_bytes,
        ),
        retry_interval_ms=_optional_int(
            data,
            "retry_interval_ms",
            "host",
            defaults.retry_interval_ms,
        ),
        platform_timeout_ms=_optional_int(
            data,
            "platform_timeout_ms",
            "host",
            defaults.platform_timeout_ms,
        ),
        composition_warn_ms=_optional_int(
            data,
            "composition_warn_ms",
            "host",
            defaults.composition_warn_ms,
        ),
        source_wait_ms=_optional_int(
            data,
            "source_wait_ms",
            "host",
            defaults.source_wait_ms,
        ),
    )


def _parse_restrict(value: JsonValue) -> ImToolRestriction:
    data = _object(value, "source.dispatch.restrict")
    _keys(data, _RESTRICT_KEYS, "source.dispatch.restrict")
    allow = _string_list(data, "allow", "source.dispatch.restrict") if "allow" in data else None
    deny = _string_list(data, "deny", "source.dispatch.restrict") if "deny" in data else None
    return ImToolRestriction(allow=allow, deny=deny)


def _parse_dispatch(value: JsonValue, defaults: ImEntryDefaults) -> ImSourceDispatch:
    data = _object(value, "source.dispatch")
    _keys(data, _DISPATCH_KEYS, "source.dispatch")
    agent_preset = _field_or_default(
        data,
        "agent_preset",
        "source.dispatch",
        defaults.agent_preset,
    )
    provider = _field_or_default(data, "provider", "source.dispatch", defaults.provider)
    model = _field_or_default(data, "model", "source.dispatch", defaults.model)
    cwd_raw = _field_or_default(data, "cwd", "source.dispatch", defaults.cwd)
    base_cwd = Path(defaults.cwd).expanduser().resolve()
    cwd_path = Path(cwd_raw).expanduser()
    if not cwd_path.is_absolute():
        cwd_path = (base_cwd / cwd_path).resolve()
    if not agent_preset.strip():
        raise ValueError("source.dispatch.agent_preset 不能为空")
    if not provider.strip():
        raise ValueError("source.dispatch.provider 不能为空; 用 --provider 或配置提供")
    if not model.strip():
        raise ValueError("source.dispatch.model 不能为空; 用 --model 或配置提供")
    output = _field_or_default(data, "output", "source.dispatch", "lark")
    delivery_raw = _field_or_default(data, "delivery", "source.dispatch", "steer")
    if delivery_raw not in ("steer", "followup", "inject"):
        raise ValueError("source.dispatch.delivery 只能是 steer, followup 或 inject")
    restrict_raw = data.get("restrict")
    restrict = None if restrict_raw is None else _parse_restrict(restrict_raw)
    prompt = _optional_string(data, "prompt", "source.dispatch")
    if prompt is None:
        prompt = DEFAULT_DISPATCHER_PROMPT
    return ImSourceDispatch(
        agent_preset=agent_preset,
        provider=provider,
        model=model,
        cwd=str(cwd_path),
        output=output,
        delivery=delivery_raw,
        restrict=restrict,
        prompt=prompt,
    )


def default_im_config_path() -> Path:
    """全局 IM 配置: 飞书凭据与白名单只填一份, 与当前目录无关."""
    return Path.home() / ".tao" / "im" / "config.json"


def _bind_mode(value: JsonValue) -> str:
    data = _object(value, "source")
    raw = data.get("bind", DEFAULT_BIND)
    if raw not in ("off", "first"):
        raise ValueError("source.bind 只能是 off 或 first")
    return cast(str, raw)


def _parse_source(
    value: JsonValue,
    lark: LarkConfig,
    defaults: ImEntryDefaults,
    bind: str = DEFAULT_BIND,
) -> ImSourceConfig:
    data = _object(value, "source")
    _keys(data, _SOURCE_KEYS, "source")
    source_id = _field_or_default(data, "id", "source", "default")
    bot = _field_or_default(data, "bot", "source", lark.bot_id)
    chats = _string_list(data, "chats", "source")
    users = _string_list(data, "users", "source")
    lead_users = _string_list(data, "lead_users", "source")
    if "*" in lead_users or not set(lead_users).issubset(users):
        raise ValueError("source.lead_users 必须逐一列入 source.users")
    if not chats and not users and bind != "first":
        raise ValueError(
            "source.bind=off 时 source 需要 chats 或 users 白名单, 避免任意用户驱动本地 agent; "
            '把 source.bind 改成 "first" 可自动绑定首个发消息的人'
        )
    store_raw = _field_or_default(data, "store", "source", "all")
    if store_raw not in ("all", "addressed"):
        raise ValueError("source.store 只能是 all 或 addressed")
    dispatch_raw = data.get("dispatch")
    dispatch = (
        _parse_dispatch(dispatch_raw, defaults)
        if dispatch_raw is not None
        else _parse_dispatch({}, defaults)
    )
    return ImSourceConfig(
        id=source_id,
        bot=bot,
        chats=chats,
        users=users,
        lead_users=lead_users,
        writable=_optional_bool(data, "writable", "source", True),
        store=store_raw,
        dispatch=dispatch,
    )


def create_im_config_template(
    path: str | Path,
    *,
    defaults: ImEntryDefaults | None = None,
) -> Path:
    """首次运行时写入可编辑的 IM 配置模板, 不覆盖已有文件.

    `source.dispatch.cwd` 写相对路径 `"."`, 每次启动按启动目录解析; 想钉死某个目录改成绝对路径.
    """
    config_path = Path(path).expanduser()
    resolved = defaults or ImEntryDefaults()
    template: dict[str, object] = {
        "lark": {
            "app_id": "",
            "app_secret": "",
            "platform": "feishu",
            "proxy": "",
        },
        "source": {
            "id": "default",
            "users": [],
            "chats": [],
            "bind": DEFAULT_BIND,
            "writable": True,
            "store": "all",
            "dispatch": {
                "agent_preset": resolved.agent_preset or "default",
                "provider": resolved.provider,
                "model": resolved.model,
                "cwd": ".",
                "output": "lark",
                "delivery": "steer",
            },
        },
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return config_path
    except OSError as error:
        raise ValueError(f"建不了 IM 配置文件 {config_path}: {error}") from error
    payload = json.dumps(template, ensure_ascii=False, indent=2) + "\n"
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except OSError as error:
        config_path.unlink(missing_ok=True)
        raise ValueError(f"写不了 IM 配置文件 {config_path}: {error}") from error
    return config_path


def _read_config(config_path: Path) -> dict[str, JsonValue]:
    if not config_path.is_file():
        raise ValueError(f"找不到 IM 配置文件 {config_path}")
    try:
        raw = cast(JsonValue, json.loads(config_path.read_text(encoding="utf-8-sig")))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"读不了 IM 配置文件 {config_path}: {error}") from error
    data = _object(raw, "IM 配置")
    _keys(data, _TOP_KEYS, "IM 配置")
    return data


def _config_error(error: ValueError, config_path: Path) -> ValueError:
    """给字段级报错补上实际读的文件, 免得改错地方."""
    suffix = f" (配置文件 {config_path}; 可用 --config 指定另一份)"
    if isinstance(error, ImError):
        return ImError(
            error.code,
            f"{error.message}{suffix}",
            permanent=error.permanent,
        )
    return ValueError(f"{error}{suffix}")


def load_im_lark_config(path: str | Path) -> LarkConfig:
    """只读 lark 段, 供 `tao im --list-chats` 在未填白名单时运行."""
    config_path = Path(path).expanduser()
    data = _read_config(config_path)
    if "lark" not in data:
        raise ValueError(f"IM 配置缺少 lark 段: {config_path}")
    try:
        return _parse_lark(data["lark"])
    except ValueError as error:
        raise _config_error(error, config_path) from error


def load_im_config(path: str | Path, *, defaults: ImEntryDefaults | None = None) -> ImEntryConfig:
    config_path = Path(path).expanduser()
    data = _read_config(config_path)
    if "lark" not in data:
        raise ValueError(f"IM 配置缺少 lark 段: {config_path}")
    if "source" not in data:
        raise ValueError(f"IM 配置缺少 source 段: {config_path}")
    resolved = defaults or ImEntryDefaults()
    try:
        lark = _parse_lark(data["lark"])
        host = ImConfig() if "host" not in data else _parse_host(data["host"])
        bind = _bind_mode(data["source"])
        source = _parse_source(data["source"], lark, resolved, bind)
    except ValueError as error:
        raise _config_error(error, config_path) from error
    return ImEntryConfig(lark=lark, source=source, host=host, bind=bind)


__all__ = (
    "DEFAULT_BIND",
    "ImEntryConfig",
    "ImEntryDefaults",
    "create_im_config_template",
    "default_im_config_path",
    "load_im_config",
    "load_im_lark_config",
)
