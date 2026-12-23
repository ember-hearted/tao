"""用户级部署设置. 仅从用户目录读取, 不信任工作区提供的 MCP 启动命令."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from agent.jobs import seconds
from agent.mcp import McpServer
from agent.permissions import APPROVAL_MODES, ApprovalMode
from agent.profile import AgentProfile
from agent.session import JsonlBackend, SessionBackend
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from ai.redis_relay import RedisRelay
from ai.sse import EventRelay
from workspace.tools.bash import BashTool


def settings_file() -> Path:
    return Path.home() / ".tao" / "settings.json"


def _object(value: object, key: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{key} 必须是 JSON 对象")
    return cast(dict[str, Any], value)


def load_settings() -> dict[str, Any]:
    path = settings_file()
    if not path.is_file():
        return {}
    return _object(json.loads(path.read_text(encoding="utf-8-sig")), str(path))


def approval_mode(value: object) -> ApprovalMode:
    if value not in APPROVAL_MODES:
        raise ValueError("审批模式应为 ask、read-only、allow 或 bypass")
    return value


def save_defaults(*, wire: str | None = None, approval: ApprovalMode | None = None) -> None:
    data = load_settings()
    if wire is not None:
        data["format"] = wire
    if approval is not None:
        data["approval"] = approval
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def session_backend(kind: str, directory: str | None, database: str | None) -> SessionBackend:
    root = Path(directory) if directory else None
    if kind == "jsonl":
        return JsonlBackend(root)
    if kind == "sqlite":
        return SQLiteBackend(database or Path.home() / ".tao" / "sessions.db", directory=root)
    if kind in ("postgres", "pg") and database:
        return PostgresBackend(os.path.expandvars(database), directory=root)
    raise ValueError("session_backend 应为 jsonl、sqlite 或 postgres, PostgreSQL 需要 database")


def event_relay(kind: str, url: str | None, prefix: str | None) -> EventRelay | None:
    if kind == "memory":
        return None
    if kind == "redis" and url and prefix:
        return RedisRelay(os.path.expandvars(url), prefix=prefix)
    raise ValueError("relay 应为 memory 或 redis, Redis 需要 redis_url 与独立的 redis_prefix")


def configure_tools(profile: AgentProfile, raw: object) -> AgentProfile:
    config = _object(raw, "tools")
    bash = _object(config.get("bash", {}), "tools.bash")
    timeouts: dict[str, float] = {}
    for name, value in config.items():
        if name == "bash":
            continue
        item = _object(value, f"tools.{name}")
        if set(item) != {"timeout"}:
            raise ValueError(f"tools.{name} 只接受 timeout")
        timeouts[name] = seconds(item["timeout"])
    job_keys = {"yield_timeout", "auto_background", "max_background_jobs"}
    process_keys = {"execution_timeout", "max_execution_timeout", "kill_grace_period"}
    if unknown := set(bash) - job_keys - process_keys:
        raise ValueError(f"未知 tools.bash 配置: {sorted(unknown)}")
    policy = profile.jobs
    if policy is not None:
        policy = replace(
            policy,
            timeouts={**policy.timeouts, **timeouts},
            **{key: bash[key] for key in job_keys if key in bash},
        )

    def configured(tool: BashTool) -> BashTool:
        return BashTool(
            execution_timeout=bash.get("execution_timeout", tool.execution_timeout),
            max_execution_timeout=bash.get("max_execution_timeout", tool.max_execution_timeout),
            kill_grace_period=bash.get("kill_grace_period", tool.kill_grace_period),
        )

    tools = tuple(configured(t) if type(t) is BashTool else t for t in profile.tools)
    return replace(profile, tools=tools, jobs=policy)


def mcp_servers(raw: object) -> dict[str, McpServer]:
    result: dict[str, McpServer] = {}
    for name, value in _object(raw, "mcpServers").items():
        options = _object(value, name).copy()
        if options.pop("disabled", False):
            continue
        if "type" in options:
            options["transport"] = options.pop("type")
        if "url" in options:
            options.setdefault("transport", "streamable-http")
        for key in ("env", "headers"):
            values = _object(options.get(key, {}), key)
            if not all(isinstance(v, str) for v in values.values()):
                raise ValueError(f"MCP {name} 的 {key} 需要字符串值")
            options[key] = {k: os.path.expandvars(v) for k, v in values.items()}
        args: list[Any] = options.get("args", [])
        if type(args) is not list or not all(isinstance(a, str) for a in args):
            raise ValueError(f"MCP {name} 的 args 应为字符串数组")
        options["args"] = tuple(args)
        try:
            result[name] = McpServer(**options)
        except TypeError as error:
            raise ValueError(f"MCP {name} 配置错误: {error}") from error
    return result
