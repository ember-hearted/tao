"""本地沙箱适配器. 默认关闭; 打开后限制写路径, 并用可用的 runner 包住命令.

没有 runner 时失败即拒绝, 不退回不受限执行. 读操作不检查.
本模块只依赖 ai, 不导入 agent 的规则层.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ai.message import JsonValue
from ai.path import PathContext, resolve_to_cwd
from ai.sandbox import SandboxMode
from ai.tool import ToolCategory

SANDBOX_UNAVAILABLE = "沙箱已启用, 但当前环境没有可用的限制执行器"


class SandboxUnavailable(RuntimeError):
    """启用了沙箱却无法施加限制."""


def _write_target(name: str, args: dict[str, JsonValue], path: PathContext) -> str | None:
    if name not in {"write", "edit"}:
        return None
    raw = args.get("path")
    if not isinstance(raw, str) or not raw:
        return None
    if name == "write" and args.get("temporary") is True:
        relative = Path(raw)
        if relative.parts[:1] != ("temp",):
            raw = str(Path("temp") / relative)
    return resolve_to_cwd(raw, path.root)


class LocalSandbox:
    """进程内沙箱. enabled 为假时所有检查直接放行."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        mode: SandboxMode = "off",
        path: PathContext | None = None,
    ) -> None:
        if mode not in {"off", "workspace-write", "read-only"}:
            raise ValueError(f"未知的沙箱模式: {mode}")
        self._enabled = enabled and mode != "off"
        self._mode: SandboxMode = mode if self._enabled else "off"
        self._path = path

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def mode(self) -> SandboxMode:
        return self._mode

    def check(
        self,
        category: ToolCategory,
        name: str,
        args: dict[str, JsonValue],
        path: PathContext,
    ) -> str | None:
        if not self._enabled or category == "read":
            return None
        if self._mode == "read-only":
            return "沙箱处于只读模式, 拒绝写与执行"
        if category == "write":
            target = _write_target(name, args, path)
            if target is None:
                return None
            root = Path(path.root).resolve()
            try:
                resolved = Path(target).resolve()
            except (OSError, ValueError, RuntimeError):
                return "沙箱拒绝写入无法解析的路径"
            if not resolved.is_relative_to(root):
                return "沙箱拒绝写入工作区外的路径"
        return None

    def wrap_argv(self, argv: list[str], *, cwd: str) -> list[str]:
        if not self._enabled:
            return argv
        runner = shutil.which("bwrap")
        if runner is None:
            raise SandboxUnavailable(SANDBOX_UNAVAILABLE)
        root = str(Path(cwd).resolve())
        wrapped = [
            runner,
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--bind",
            root,
            root,
            "--dev",
            "/dev",
            "--proc",
            "/proc",
        ]
        tmp = os.environ.get("TMPDIR") or "/tmp"
        if Path(tmp).is_dir():
            wrapped.extend(["--bind", tmp, tmp])
        wrapped.extend(["--chdir", cwd, "--", *argv])
        return wrapped


def sandbox_from_flag(
    enabled: bool, *, cwd: str, mode: SandboxMode = "workspace-write"
) -> LocalSandbox:
    """外壳装配入口. 未打开时返回关闭的适配器."""
    if not enabled:
        return LocalSandbox(enabled=False, mode="off")
    return LocalSandbox(enabled=True, mode=mode, path=PathContext.from_cwd(cwd))


__all__ = (
    "SANDBOX_UNAVAILABLE",
    "LocalSandbox",
    "SandboxUnavailable",
    "sandbox_from_flag",
)
