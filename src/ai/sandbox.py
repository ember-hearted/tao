"""可选执行沙箱的契约. 默认关闭; 打开后由适配器限制写与命令.

工具不实现这套接口. 循环在规则放行之后、真正执行之前询问适配器.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, Protocol, get_args

from ai.message import JsonValue
from ai.path import PathContext

SandboxMode = Literal["off", "workspace-write", "read-only"]
SANDBOX_MODES: tuple[SandboxMode, ...] = get_args(SandboxMode)

type ArgvWrapper = Callable[[list[str]], list[str]]


class SandboxAdapter(Protocol):
    """可插拔沙箱. enabled 为假时循环完全不询问它."""

    @property
    def enabled(self) -> bool: ...

    @property
    def mode(self) -> SandboxMode: ...

    def check(
        self,
        category: Literal["read", "write", "exec"],
        name: str,
        args: dict[str, JsonValue],
        path: PathContext,
    ) -> str | None: ...

    def wrap_argv(self, argv: list[str], *, cwd: str) -> list[str]: ...


__all__ = (
    "SANDBOX_MODES",
    "ArgvWrapper",
    "SandboxAdapter",
    "SandboxMode",
)
