"""工具执行前的规则层. 工具只负责做事, 能不能跑由这里决定.

旧模式只限制写路径. workspace-write 对越界或敏感调用要求单次确认.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Literal, Protocol

from ai.message import JsonValue
from ai.path import PathContext, resolve_to_cwd
from ai.providers.config import user_models_path
from ai.tool import ToolCategory

type RuleDecision = Literal["allow", "ask", "deny"]

DENIED_WRITE = "拒绝写入工作区外或受保护的文件"
_SOURCE = Path(__file__).resolve().parents[1]
_PACKAGES = tuple(_SOURCE / name for name in ("agent", "ai", "app", "workspace"))


@dataclass(frozen=True, slots=True, kw_only=True)
class RuleCall:
    category: ToolCategory
    name: str
    args: dict[str, JsonValue]
    path: PathContext
    mode: str = "ask"


class Rule(Protocol):
    """一条可组合规则. 返回 deny 时带上原因; allow 表示本条不拦截."""

    def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]: ...


def write_target(call: RuleCall) -> str | None:
    """从 write/edit 参数取出将要写入的绝对路径. 其它工具返回 None."""
    if call.name not in {"write", "edit"}:
        return None
    raw = call.args.get("path")
    if not isinstance(raw, str) or not raw:
        return None
    if call.name == "write" and call.args.get("temporary") is True:
        relative = Path(raw)
        if relative.parts[:1] != ("temp",):
            raw = str(Path("temp") / relative)
    return resolve_to_cwd(raw, call.path.root)


def _protected_target(target: Path, root: Path, *, workspace: bool = False) -> bool:
    credentials = Path(os.environ.get("DSH_CREDENTIALS", "~/.dsh/.credentials.yaml"))
    configs = {user_models_path().resolve(), credentials.expanduser().resolve()}
    private = (*_PACKAGES, Path.home() / ".tao", root / ".agents" / "agents")
    try:
        resolved = target.resolve()
    except (OSError, ValueError, RuntimeError):
        return True
    if not resolved.is_relative_to(root) or resolved in configs:
        return True
    if workspace:
        if any(_SENSITIVE.fullmatch(part) for part in (*target.parts, *resolved.parts)):
            return True
    elif any(resolved.is_relative_to(directory) for directory in private):
        return True
    protected_parts = {".tao", ".git", ".env", ".credentials.yaml"}
    if any(part.casefold() in protected_parts for part in resolved.parts):
        return True
    if os.name == "nt" and any(":" in part for part in resolved.parts[1:]):
        return True
    try:
        info = os.lstat(resolved)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


_SENSITIVE = re.compile(
    r"\.env(?:\..*)?|\.agents|\.tao|\.git|\.ssh|\.aws|\.gnupg|\.npmrc|\.netrc|\.gitconfig|"
    r"id_(?:rsa|ed25519)|.*\.(?:pem|key|p12)|\.?credentials(?:\..*)?|secrets?(?:\..*)?",
    re.I,
)
_SIMPLE_COMMANDS = {
    "cat",
    "cp",
    "echo",
    "grep",
    "head",
    "ls",
    "mkdir",
    "mv",
    "printf",
    "pwd",
    "rg",
    "sort",
    "tail",
    "touch",
    "wc",
    "pytest",
    "ruff",
}


def _local_command(command: JsonValue, root: Path) -> bool:
    """只识别简单命令. 不模拟 shell 展开、管道、目录切换或脚本行为, 不提供隔离."""
    if not isinstance(command, str) or re.search(r"[\r\n;&|`$(){}*?\[\\~<]", command):
        return False
    if re.search(
        r"API[_-]?KEY|TOKEN|PASSWORD|SECRET|DSH_CREDENTIALS|TAO_MODELS_FILE|PRIVATE_KEY",
        command,
        re.I,
    ):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=">")
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = list(lexer)
    if not words:
        return False
    if words[0] == "git" and len(words) > 1 and words[1] in {"status", "diff", "log", "ls-files"}:
        words = words[2:]
    elif words[:2] == ["uv", "run"] and len(words) > 2 and words[2] in {"pytest", "ruff"}:
        words = words[3:]
    elif words[0] in _SIMPLE_COMMANDS:
        words = words[1:]
    else:
        return False
    for word in words:
        if word in {">", ">>"}:
            continue
        if word.startswith(("--pre", "--ext-diff", "--exec", "--upload")):
            return False
        value = word.split("=", 1)[-1] if word.startswith("-") else word
        if value.startswith("-") and ("/" in value or "." in value):
            return False
        if (os.name == "nt" and value.startswith("/")) or _foreign_path(value):
            return False
        if _protected_target(root / value, root, workspace=True):
            return False
    return True


def _foreign_path(value: str) -> bool:
    return os.name != "nt" and (bool(PureWindowsPath(value).drive) or "\\" in value)


def _workspace_local(call: RuleCall, root: Path) -> bool:
    if call.category == "exec":
        return call.name == "bash" and _local_command(call.args.get("command"), root)
    raw = call.args.get("path", ".")
    if not isinstance(raw, str) or _foreign_path(raw.removeprefix("@")):
        return False
    if call.category == "write":
        target = write_target(call)
        if target is None:
            return False
        if (
            call.name == "write"
            and call.args.get("temporary") is True
            and not Path(target).resolve().is_relative_to(root / "temp")
        ):
            return False
    else:
        target = call.path.resolve_read(raw) if call.name == "read" else call.path.resolve(raw)
    return not _protected_target(Path(target), root, workspace=True)


class WriteBoundaryRule:
    """旧模式保留写入硬边界, workspace-write 在边界处改为请求确认."""

    def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
        if call.mode == "workspace-write":
            try:
                if _workspace_local(call, Path(call.path.root).resolve()):
                    return "allow", None
            except (OSError, ValueError, RuntimeError):
                return "ask", "无法解析工作区路径或命令"
            return "ask", "调用涉及工作区外、敏感或无法确定范围的操作"
        if call.mode in {"bypass", "full-access", "danger-full-access", "auto-review"}:
            return "allow", None
        if call.category != "write":
            return "allow", None
        target = write_target(call)
        if target is None:
            return "allow", None
        root = Path(call.path.root)
        if _protected_target(Path(target), root):
            return "deny", DENIED_WRITE
        if call.name == "write" and call.args.get("temporary") is True:
            resolved = Path(target).resolve()
            if not resolved.is_relative_to(root / "temp"):
                return "deny", DENIED_WRITE
        return "allow", None


class RulePipeline:
    """按登记顺序跑规则. 任一条 deny 即拒绝, 后面的规则不能翻回允许."""

    def __init__(self, rules: Sequence[Rule] | None = None) -> None:
        self._rules = tuple(rules) if rules is not None else (WriteBoundaryRule(),)

    def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
        prompt = None
        for rule in self._rules:
            decision, reason = rule.decide(call)
            if decision == "deny":
                return "deny", reason or "规则拒绝了这次调用"
            if decision == "ask":
                prompt = reason or "规则要求人工审批"
        return ("ask", prompt) if prompt else ("allow", None)


DEFAULT_RULES = RulePipeline()


__all__ = (
    "DEFAULT_RULES",
    "DENIED_WRITE",
    "Rule",
    "RuleCall",
    "RuleDecision",
    "RulePipeline",
    "WriteBoundaryRule",
    "write_target",
)
