"""用户级部署设置. 仅从用户目录读取, 不信任工作区提供的 MCP 启动命令."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from agent.jobs import seconds
from agent.mcp import McpServer
from agent.permissions import PRIMARY_MODES, ApprovalMode, normalize_approval
from agent.profile import AgentProfile
from agent.prompt import OUTPUT_LANGUAGE_DEFAULT, OUTPUT_LANGUAGES
from agent.session import JsonlBackend, SessionBackend, SessionStore, workspace_key, workspace_path
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from ai.redis_relay import RedisRelay
from ai.sse import EventRelay
from workspace.tools.bash import BashTool

DEFAULT_APPROVAL: ApprovalMode = "workspace-write"
_SETTINGS_LOCK = threading.Lock()
APPROVAL_USAGE = "<" + "|".join(PRIMARY_MODES) + ">"
APPROVAL_WARNING = "bypass 跳过审批; auto-review 由 AI 审批, 高危操作仍询问用户, 但可能误放行。"

SettingKind = Literal["select", "toggle", "number"]
SettingSurface = Literal["web", "tui"]

DEFAULT_AUTO_TITLE_ROUNDS = 3
AUTO_TITLE_ROUNDS_MAX = 99
WORKTREE_MODES = ("workspace", "home")
DEFAULT_WORKTREE_MODE = "workspace"
WORKTREE_USAGE = "<" + "|".join(WORKTREE_MODES) + ">"
OUTPUT_LANGUAGE_USAGE = "<" + "|".join(OUTPUT_LANGUAGES) + ">"


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """一条用户可改的设置. surfaces 列出必须同步出现的界面."""

    key: str
    label: str
    kind: SettingKind
    surfaces: tuple[SettingSurface, ...]
    default: object


# Web 设置弹窗与 TUI /settings 共用这一份清单. 新增设置先加到这里, 再接到各界面.
UI_SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec("approval", "全局默认审批模式", "select", ("web", "tui"), DEFAULT_APPROVAL),
    SettingSpec("workspace_approval", "工作区审批模式", "select", ("web", "tui"), "inherit"),
    SettingSpec("auto_review", "显示自动审批档位", "toggle", ("web", "tui"), False),
    SettingSpec("sandbox", "执行沙箱 (实验性)", "toggle", ("web", "tui"), False),
    SettingSpec("auto_title", "自动更新会话标题", "toggle", ("web", "tui"), False),
    SettingSpec(
        "auto_title_rounds",
        "自动更新标题轮数",
        "number",
        ("web", "tui"),
        DEFAULT_AUTO_TITLE_ROUNDS,
    ),
    SettingSpec("worktree", "Worktree 位置", "select", ("web", "tui"), DEFAULT_WORKTREE_MODE),
    SettingSpec(
        "output_language",
        "输出语言",
        "select",
        ("web", "tui"),
        OUTPUT_LANGUAGE_DEFAULT,
    ),
    SettingSpec("format", "默认 SSE 格式", "select", ("web",), "ag-ui"),
    SettingSpec("file_viewer", "文件打开方式", "select", ("web",), None),
    SettingSpec("thinking", "思考档位", "select", ("web", "tui"), None),
    SettingSpec("provider", "provider", "select", ("web", "tui"), ""),
    SettingSpec("model", "model", "select", ("web", "tui"), ""),
)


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
    mode = normalize_approval(value)
    if mode is None:
        raise ValueError(f"审批模式应为 {APPROVAL_USAGE}。{APPROVAL_WARNING}")
    return mode


def approval_override(value: object) -> ApprovalMode | None:
    return None if value == "inherit" else approval_mode(value)


@dataclass(frozen=True, slots=True)
class ApprovalDefaults:
    global_mode: ApprovalMode = DEFAULT_APPROVAL
    workspace: ApprovalMode | None = None

    @property
    def effective(self) -> ApprovalMode:
        return self.workspace or self.global_mode

    @classmethod
    def load(cls, cwd: str, fallback: ApprovalMode = DEFAULT_APPROVAL) -> ApprovalDefaults:
        config = load_settings()
        overrides = _object(config.get("workspace_approvals", {}), "workspace_approvals")
        key = workspace_key(workspace_path(cwd))
        return cls(
            approval_mode(config.get("approval", fallback)),
            approval_override(overrides.get(key, "inherit")),
        )


def sandbox_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("sandbox 应为 true 或 false")
    return value


def sandbox_choice(value: str) -> bool:
    token = value.strip().lower()
    if token in {"on", "true", "1", "开"}:
        return True
    if token in {"off", "false", "0", "关"}:
        return False
    raise ValueError("用法: /settings sandbox <on|off>")


def auto_title_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("auto_title 应为 true 或 false")
    return value


def auto_title_choice(value: str) -> bool:
    token = value.strip().lower()
    if token in {"on", "true", "1", "开"}:
        return True
    if token in {"off", "false", "0", "关"}:
        return False
    raise ValueError("用法: /settings auto_title <on|off>")


def auto_review_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("auto_review 应为 true 或 false")
    return value


def auto_review_choice(value: str) -> bool:
    token = value.strip().lower()
    if token in {"on", "true", "1", "开"}:
        return True
    if token in {"off", "false", "0", "关"}:
        return False
    raise ValueError("用法: /settings auto_review <on|off>")


def auto_review_config() -> bool:
    """读用户设置里的自动审批档位开关; 文件不可读或格式坏时按隐藏处理."""
    try:
        config = load_settings()
    except (OSError, ValueError):
        return False
    return config.get("auto_review") is True


def parse_auto_title_rounds(value: object) -> int:
    """自动标题轮数: 1 到 99 的整数, 也收字符串形式的命令参数."""
    message = f"auto_title_rounds 应为 1 到 {AUTO_TITLE_ROUNDS_MAX} 的整数"
    if isinstance(value, bool):
        raise ValueError(message)
    if isinstance(value, int):
        rounds = value
    elif isinstance(value, str) and value.strip().isdecimal():
        rounds = int(value.strip())
    else:
        raise ValueError(message)
    if not 1 <= rounds <= AUTO_TITLE_ROUNDS_MAX:
        raise ValueError(message)
    return rounds


def auto_title_values(config: Mapping[str, object]) -> tuple[bool, int]:
    """从设置对象取 (是否开启, 轮数); 轮数无效时回落默认值."""
    enabled = config.get("auto_title", False) is True
    try:
        rounds = parse_auto_title_rounds(config.get("auto_title_rounds", DEFAULT_AUTO_TITLE_ROUNDS))
    except ValueError:
        rounds = DEFAULT_AUTO_TITLE_ROUNDS
    return enabled, rounds


def auto_title_config() -> tuple[bool, int]:
    """读用户设置里的自动标题配置; 文件不可读或格式坏时按关闭处理."""
    try:
        config = load_settings()
    except (OSError, ValueError):
        return False, DEFAULT_AUTO_TITLE_ROUNDS
    return auto_title_values(cast(dict[str, object], config))


def worktree_mode(value: object) -> str:
    if not isinstance(value, str) or value.strip() not in WORKTREE_MODES:
        raise ValueError(f"worktree 应为 {' 或 '.join(WORKTREE_MODES)}")
    return value.strip()


def worktree_choice(value: str) -> str:
    token = value.strip().lower()
    if token in {"workspace", "工作区"}:
        return "workspace"
    if token in {"home", "user", "用户"}:
        return "home"
    raise ValueError(f"用法: /settings worktree {WORKTREE_USAGE}")


def worktree_config() -> str:
    """读用户设置里的 Worktree 位置; 文件不可读或值无效时落在工作区 .worktree."""
    try:
        config = load_settings()
    except (OSError, ValueError):
        return DEFAULT_WORKTREE_MODE
    try:
        return worktree_mode(config.get("worktree", DEFAULT_WORKTREE_MODE))
    except ValueError:
        return DEFAULT_WORKTREE_MODE


def output_language_mode(value: object) -> str:
    if not isinstance(value, str) or value.strip() not in OUTPUT_LANGUAGES:
        raise ValueError(f"output_language 应为 {' 或 '.join(OUTPUT_LANGUAGES)}")
    return value.strip()


def output_language_choice(value: str) -> str:
    token = value.strip().lower()
    aliases = {
        "auto": "auto",
        "follow": "auto",
        "follow-user": "auto",
        "跟随": "auto",
        "跟随用户": "auto",
        "zh": "zh",
        "cn": "zh",
        "chinese": "zh",
        "中文": "zh",
        "en": "en",
        "english": "en",
        "英文": "en",
    }
    language = aliases.get(token)
    if language is None:
        raise ValueError(f"用法: /settings output_language {OUTPUT_LANGUAGE_USAGE}")
    return language


def output_language_config() -> str:
    """读用户设置里的输出语言; 文件不可读或值无效时回落到跟随用户."""
    try:
        config = load_settings()
    except (OSError, ValueError):
        return OUTPUT_LANGUAGE_DEFAULT
    try:
        return output_language_mode(config.get("output_language", OUTPUT_LANGUAGE_DEFAULT))
    except ValueError:
        return OUTPUT_LANGUAGE_DEFAULT


def save_defaults(
    *,
    wire: str | None = None,
    approval: ApprovalMode | None = None,
    workspace_approval: tuple[str, ApprovalMode | None] | None = None,
    sandbox: bool | None = None,
    auto_title: bool | None = None,
    auto_title_rounds: int | None = None,
    worktree: str | None = None,
    output_language: str | None = None,
    auto_review: bool | None = None,
    file_viewer: Mapping[str, object] | None = None,
) -> None:
    with _SETTINGS_LOCK:
        data = load_settings()
        if workspace_approval is not None:
            cwd, mode = workspace_approval
            key = workspace_key(workspace_path(cwd))
            overrides = _object(data.get("workspace_approvals", {}), "workspace_approvals")
            if mode is None:
                overrides.pop(key, None)
            else:
                overrides[key] = mode
            if overrides:
                data["workspace_approvals"] = overrides
            else:
                data.pop("workspace_approvals", None)
        if file_viewer is not None:
            data["file_viewer"] = dict(file_viewer)
        if wire is not None:
            data["format"] = wire
        if approval is not None:
            data["approval"] = approval
        if sandbox is not None:
            data["sandbox"] = sandbox_flag(sandbox)
        if auto_title is not None:
            data["auto_title"] = auto_title_flag(auto_title)
        if auto_title_rounds is not None:
            data["auto_title_rounds"] = parse_auto_title_rounds(auto_title_rounds)
        if worktree is not None:
            data["worktree"] = worktree_mode(worktree)
        if output_language is not None:
            data["output_language"] = output_language_mode(output_language)
        if auto_review is not None:
            data["auto_review"] = auto_review_flag(auto_review)
        _write_settings(settings_file(), data)


def _write_settings(path: Path, data: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _approval_file(cwd: str, path: Path) -> Path:
    root = settings_file().parent / "approvals" / workspace_key(workspace_path(cwd))
    return root / f"{workspace_key(path.resolve())}.json"


def clear_session_approval(cwd: str, path: Path) -> None:
    _approval_file(cwd, path).unlink(missing_ok=True)


def session_approval(cwd: str, store: SessionStore) -> ApprovalMode | None:
    """审批只信任用户目录。分支、复制到其他路径的日志和新草稿不继承授权。"""
    header = store.header
    if header is None:
        return None
    path = _approval_file(cwd, store.path)
    try:
        data = _object(json.loads(path.read_text(encoding="utf-8")), str(path))
    except FileNotFoundError:
        return None
    if data.get("id") != header.id or data.get("at") != header.at or data.get("cwd") != header.cwd:
        return None
    return approval_mode(data.get("approval"))


def save_session_approval(cwd: str, store: SessionStore, mode: ApprovalMode | None) -> None:
    if mode is None:
        clear_session_approval(cwd, store.path)
        return
    header = store.ensure_header()
    _write_settings(
        _approval_file(cwd, store.path),
        {"id": header.id, "at": header.at, "cwd": header.cwd, "approval": mode},
    )


def initial_approvals(
    cwd: str, store: SessionStore, fallback: ApprovalMode, *, locked: bool, resume: bool
) -> tuple[ApprovalDefaults, ApprovalMode | None]:
    if locked:
        return ApprovalDefaults(fallback), None
    defaults = ApprovalDefaults.load(cwd, fallback)
    if resume:
        return defaults, session_approval(cwd, store)
    if store.header is not None:
        clear_session_approval(cwd, store.path)
    return defaults, None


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
