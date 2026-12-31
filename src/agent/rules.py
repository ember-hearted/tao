"""工具执行前的规则层. 工具只负责做事, 能不能跑由这里决定.

旧模式只限制写路径. workspace-write 放行工作区, 越界的非读取操作直接拒绝.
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
_READ_ONLY_COMMANDS = {
    "basename",
    "cat",
    "date",
    "diff",
    "dirname",
    "du",
    "echo",
    "file",
    "find",
    "grep",
    "head",
    "ls",
    "printf",
    "pwd",
    "readlink",
    "realpath",
    "rg",
    "sleep",
    "sort",
    "stat",
    "tail",
    "tree",
    "true",
    "false",
    "uniq",
    "wc",
    "which",
    "whoami",
}
_WRITE_COMMANDS = {
    "awk",
    "chmod",
    "chown",
    "chgrp",
    "cp",
    "install",
    "ln",
    "mkdir",
    "mkfifo",
    "mv",
    "rm",
    "rmdir",
    "sed",
    "split",
    "tar",
    "tee",
    "touch",
    "truncate",
    "unzip",
    "zip",
}
_DEV_COMMANDS = {
    "black",
    "bun",
    "cargo",
    "cmake",
    "deno",
    "eslint",
    "go",
    "hatch",
    "java",
    "javac",
    "jest",
    "just",
    "make",
    "meson",
    "mocha",
    "mypy",
    "ninja",
    "node",
    "npm",
    "npx",
    "nox",
    "perl",
    "php",
    "pip",
    "pip3",
    "pnpm",
    "poetry",
    "prettier",
    "pyright",
    "pytest",
    "python",
    "python3",
    "ruby",
    "ruff",
    "rustc",
    "tox",
    "tsc",
    "uv",
    "vite",
    "vitest",
    "yarn",
}
_INTERPRETERS = {"bun", "deno", "node", "perl", "php", "python", "python3", "ruby"}
_GIT_READ = {
    "blame",
    "count-objects",
    "describe",
    "diff",
    "for-each-ref",
    "fsck",
    "grep",
    "log",
    "ls-files",
    "reflog",
    "rev-parse",
    "show",
    "show-ref",
    "shortlog",
    "status",
}
_GIT_COMMANDS = _GIT_READ | {
    "add",
    "apply",
    "branch",
    "checkout",
    "cherry-pick",
    "clean",
    "commit",
    "config",
    "gc",
    "init",
    "merge",
    "mv",
    "rebase",
    "reset",
    "restore",
    "revert",
    "rm",
    "stash",
    "switch",
    "tag",
    "worktree",
}
_EXTERNAL_SUBCOMMANDS = {
    "adduser",
    "deploy",
    "login",
    "logout",
    "owner",
    "publish",
    "token",
    "unpublish",
}
_REDIRECTS = {">", ">>", "<"}
_SEPARATORS = {"|", "||", "&&", ";"}


def _inside_workspace(raw: str, root: Path) -> bool:
    if _foreign_path(raw):
        return False
    try:
        expanded = Path(raw).expanduser() if raw.startswith("~") else Path(raw)
        target = expanded if expanded.is_absolute() else root / expanded
        return target.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def _path_tokens(token: str) -> tuple[str, ...]:
    if token.startswith("-"):
        if "=" not in token:
            return ()
        value = token.split("=", 1)[1]
        return (value,) if value else ()
    return (token,)


def _command_segment(segment: list[str], root: Path) -> bool:
    while segment and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", segment[0]):
        segment = segment[1:]
    if not segment:
        return False
    head, *rest = segment
    read_only = False
    if "/" in head or "\\" in head:
        if _foreign_path(head) or not _inside_workspace(head, root):
            return False
        target = Path(head).expanduser() if head.startswith("~") else Path(head)
        if not (target if target.is_absolute() else root / target).resolve().is_file():
            return False
    elif head in _READ_ONLY_COMMANDS:
        read_only = True
    elif head in _WRITE_COMMANDS or head in _DEV_COMMANDS:
        if rest and rest[0] in _EXTERNAL_SUBCOMMANDS:
            return False
    elif head == "git":
        if not rest or rest[0].startswith("-") or rest[0] not in _GIT_COMMANDS:
            return False
        read_only = rest[0] in _GIT_READ
    else:
        return False
    if head in _INTERPRETERS and any(item in {"-c", "-e", "--eval", "-"} for item in rest):
        return False
    for token in rest:
        for raw in _path_tokens(token):
            if _foreign_path(raw):
                return False
            if not read_only and not _inside_workspace(raw, root):
                return False
    return True


def _command_allowed(command: JsonValue, root: Path) -> bool:
    """只放行能解析的工作区命令. 不模拟 shell 展开, 也不隔离真正执行的子进程."""
    if not isinstance(command, str) or not command.strip():
        return False
    if re.search(r"[$`\r\n]|[<>]\(", command):
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens:
        return False
    segments: list[list[str]] = [[]]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _SEPARATORS:
            if not segments[-1] or index + 1 >= len(tokens):
                return False
            segments.append([])
            index += 1
            continue
        if token in _REDIRECTS or token == ">&":
            if not segments[-1] or index + 1 >= len(tokens):
                return False
            target = tokens[index + 1]
            if (
                token in {">", ">>"}
                and not _inside_workspace(target, root)
                and target != os.devnull
            ):
                return False
            if token == ">&" and not target.isdecimal() and not _inside_workspace(target, root):
                return False
            index += 2
            continue
        if token and all(char in "|&;<>" for char in token):
            return False
        segments[-1].append(token)
        index += 1
    return all(_command_segment(segment, root) for segment in segments if segment)


def _foreign_path(value: str) -> bool:
    return os.name != "nt" and (bool(PureWindowsPath(value).drive) or "\\" in value)


_WORKSPACE_TASK_WRITES = frozenset(
    {
        "team_plan",
        "team_task_add",
        "team_task_claim",
        "team_task_complete",
        "team_task_release",
        "team_task_reopen",
        "team_task_reassign",
        "lead_ack",
        "lead_ask",
        "lead_assign",
        "lead_cancel",
        "lead_decide",
        "lead_gate",
        "lead_message",
        "lead_notify",
        "lead_retry",
        "lead_review",
        "lead_send",
        "lead_spawn",
        "workspace_note_update",
    }
)


def _workspace_write(call: RuleCall, root: Path) -> tuple[RuleDecision, str | None]:
    if call.category == "read":
        return "allow", None
    if call.category == "write":
        if call.name in _WORKSPACE_TASK_WRITES:
            return "allow", None
        target = write_target(call)
        if target is None:
            return "deny", "无法确认写入目标在工作区内, 已拒绝"
        if _inside_workspace(target, root):
            return "allow", None
        return "deny", "拒绝写入工作区外的文件"
    if call.category == "exec":
        if call.name != "bash":
            return "deny", "拒绝执行工作区外的操作"
        if not _command_allowed(call.args.get("command"), root):
            return "deny", "拒绝执行工作区外或无法确定范围的命令"
        return "allow", None
    return "deny", "拒绝执行工作区外的操作"


class WriteBoundaryRule:
    """旧模式保留写入硬边界, workspace-write 在工作区内放行."""

    def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
        if call.mode == "workspace-write":
            try:
                return _workspace_write(call, Path(call.path.root).resolve())
            except (OSError, ValueError, RuntimeError):
                return "deny", "无法解析工作区路径或命令"
        if call.mode in {"bypass", "auto-review"}:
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
