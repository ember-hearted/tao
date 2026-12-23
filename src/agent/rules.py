"""工具执行前的规则层. 工具只负责做事, 能不能跑由这里决定.

读工具默认不挂路径规则. 写工具的工作区边界与受保护路径在这里检查,
规则可以单独替换, 不改工具实现. `bypass` 跳过写路径边界.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from ai.message import JsonValue
from ai.path import PathContext, resolve_to_cwd
from ai.providers.config import user_models_path
from ai.tool import ToolCategory

type RuleDecision = Literal["allow", "deny"]

DENIED_WRITE = "拒绝写入工作区外或受保护的文件"
_SOURCE = Path(__file__).resolve().parents[1]
_PACKAGES = tuple(_SOURCE / name for name in ("agent", "ai", "app", "workspace"))


@dataclass(frozen=True, slots=True, kw_only=True)
class RuleCall:
    """一次待判定的工具调用."""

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


def _protected_write(target: Path, root: Path) -> bool:
    credentials = Path(os.environ.get("DSH_CREDENTIALS", "~/.dsh/.credentials.yaml"))
    configs = {user_models_path().resolve(), credentials.expanduser().resolve()}
    private = (*_PACKAGES, Path.home() / ".tao", root / ".agents" / "agents")
    try:
        resolved = target.resolve()
    except (OSError, ValueError, RuntimeError):
        return True
    if not resolved.is_relative_to(root) or resolved in configs:
        return True
    if any(resolved.is_relative_to(directory) for directory in private):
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


class WriteBoundaryRule:
    """写工具只能落在会话工作区内的普通文件. 读工具直接放行."""

    def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
        if call.category == "read" or call.mode == "bypass":
            return "allow", None
        if call.category != "write":
            return "allow", None
        target = write_target(call)
        if target is None:
            return "allow", None
        root = Path(call.path.root)
        if _protected_write(Path(target), root):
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
        for rule in self._rules:
            decision, reason = rule.decide(call)
            if decision == "deny":
                return "deny", reason or "规则拒绝了这次调用"
        return "allow", None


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
