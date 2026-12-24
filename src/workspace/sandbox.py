"""本地沙箱适配器. 默认关闭; 打开后限制写路径, 并用当前平台的 runner 包住命令.

Linux 用 bubblewrap, macOS 用 sandbox-exec 的 Seatbelt 配置, Windows 用 WSL 里的
bubblewrap. 没有 runner 时失败即拒绝, 不退回不受限执行. 读操作不检查.
本模块只依赖 ai, 不导入 agent 的规则层.
"""

from __future__ import annotations

import ntpath
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ai.message import JsonValue
from ai.path import PathContext, resolve_to_cwd
from ai.process import spawn
from ai.sandbox import SandboxMode
from ai.tool import ToolCategory

SANDBOX_UNAVAILABLE = "沙箱已启用, 但当前环境没有可用的限制执行器"
_WINDOWS_PATH_ERROR = "Windows 沙箱只支持盘符路径, 不支持 UNC 或相对路径"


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


def _temp_directory() -> str:
    raw = os.environ.get("TMPDIR") or tempfile.gettempdir()
    path = Path(raw)
    if not path.is_dir():
        return ""
    return str(path.resolve())


def _bwrap_args(
    runner: str,
    argv: list[str],
    *,
    root: str,
    mode: SandboxMode,
    temp: str,
) -> list[str]:
    arguments = [runner, "--die-with-parent", "--ro-bind", "/", "/"]
    arguments.extend(["--ro-bind" if mode == "read-only" else "--bind", root, root])
    arguments.extend(["--dev", "/dev", "--proc", "/proc"])
    if temp and temp != root:
        arguments.extend(["--ro-bind" if mode == "read-only" else "--bind", temp, temp])
    arguments.extend(["--chdir", root, "--", *argv])
    return arguments


def _seatbelt_string(value: str) -> str:
    if any(char in value for char in "\r\n\0"):
        raise SandboxUnavailable("沙箱无法安全表示包含控制字符的路径")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _seatbelt_profile(*, root: str, mode: SandboxMode, temp: str) -> str:
    rules = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec*)",
        "(allow process-fork)",
        "(allow process-info* (target same-sandbox))",
        "(allow signal (target same-sandbox))",
        "(allow file-read*)",
        "(allow network*)",
        "(allow system-socket)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow ipc-posix-shm)",
    ]
    writable = [root] if mode != "read-only" else []
    if writable and temp and temp != root:
        writable.append(temp)
    targets = '(literal "/dev/null")' + "".join(
        f" (subpath {_seatbelt_string(path)})" for path in writable
    )
    rules.append(f"(allow file-write* {targets})")
    return "\n".join(rules)


def _wsl_path(path: str) -> str:
    text = path.replace("\\", "/")
    drive, rest = ntpath.splitdrive(text)
    if len(drive) != 2 or drive[1] != ":" or not drive[0].isalpha():
        raise SandboxUnavailable(f"{_WINDOWS_PATH_ERROR}: {path}")
    parts = [part for part in rest.split("/") if part]
    base = f"/mnt/{drive[0].lower()}"
    return f"{base}/{'/'.join(parts)}" if parts else base


def _wsl_shell_argv(argv: list[str]) -> list[str]:
    if not argv or ntpath.basename(argv[0]).lower() not in {"bash", "bash.exe"}:
        raise SandboxUnavailable("Windows 沙箱只包装 bash 命令")
    return ["/bin/bash", *argv[1:]]


def _find_wsl_bwrap() -> tuple[str, str] | None:
    wsl = shutil.which("wsl.exe") or shutil.which("wsl")
    if wsl is None:
        return None
    try:
        probe = spawn([wsl, "-e", "sh", "-c", "command -v bwrap"])
    except OSError:
        return None
    try:
        output, _ = probe.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        probe.kill()
        probe.wait()
        return None
    if probe.returncode != 0:
        return None
    lines = [
        line.strip() for line in output.decode("utf-8", "replace").splitlines() if line.strip()
    ]
    candidate = lines[-1] if lines else ""
    if not candidate.startswith("/"):
        return None
    return wsl, candidate


def _wsl_bwrap_args(
    wsl: str,
    runner: str,
    argv: list[str],
    *,
    root: str,
    mode: SandboxMode,
) -> list[str]:
    arguments = [wsl, "-e", runner, "--die-with-parent", "--ro-bind", "/", "/"]
    arguments.extend(["--ro-bind" if mode == "read-only" else "--bind", root, root])
    arguments.extend(["--dev", "/dev", "--proc", "/proc"])
    arguments.extend(["--ro-bind" if mode == "read-only" else "--bind", "/tmp", "/tmp"])
    arguments.extend(["--chdir", root, "--", *argv])
    return arguments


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
        self._wsl_checked = False
        self._wsl: tuple[str, str] | None = None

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
        platform = sys.platform
        if platform.startswith("linux"):
            runner = shutil.which("bwrap")
            if runner is None:
                raise SandboxUnavailable(f"{SANDBOX_UNAVAILABLE}: 未找到 bwrap (bubblewrap)")
            return _bwrap_args(
                runner,
                argv,
                root=str(Path(cwd).resolve()),
                mode=self._mode,
                temp=_temp_directory(),
            )
        if platform == "darwin":
            runner = shutil.which("sandbox-exec")
            if runner is None:
                raise SandboxUnavailable(f"{SANDBOX_UNAVAILABLE}: 未找到 sandbox-exec")
            root = str(Path(cwd).resolve())
            profile = _seatbelt_profile(root=root, mode=self._mode, temp=_temp_directory())
            return [runner, "-p", profile, *argv]
        if platform in {"win32", "cygwin", "msys"}:
            wsl, runner = self._windows_bwrap()
            root = _wsl_path(ntpath.abspath(cwd))
            return _wsl_bwrap_args(wsl, runner, _wsl_shell_argv(argv), root=root, mode=self._mode)
        raise SandboxUnavailable(f"{SANDBOX_UNAVAILABLE}: 平台 {platform} 没有可用的限制执行器")

    def _windows_bwrap(self) -> tuple[str, str]:
        if not self._wsl_checked:
            self._wsl_checked = True
            self._wsl = _find_wsl_bwrap()
        if self._wsl is None:
            raise SandboxUnavailable(
                f"{SANDBOX_UNAVAILABLE}: Windows 需要 WSL 中可用的 bwrap (bubblewrap)"
            )
        return self._wsl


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
