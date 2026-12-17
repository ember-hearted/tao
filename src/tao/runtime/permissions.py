from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from ..ai.types import Tool

type Mode = Literal["read-only", "ask", "allow"]
type Approval = Callable[[Tool, dict], Awaitable[bool]]
MODES = ("read-only", "ask", "allow")


@dataclass
class Permissions:
    mode: Mode = "read-only"
    overrides: dict[str, Mode] = field(default_factory=dict)
    confirm: Approval | None = None

    def __post_init__(self):
        if any(v not in MODES for v in (self.mode, *self.overrides.values())):
            raise ValueError("unknown approval mode")

    async def __call__(self, tool: Tool, args: dict) -> bool:
        mode = self.overrides.get(tool.name, self.mode)
        if tool.category == "read" or mode == "allow":
            return True
        return bool(mode == "ask" and self.confirm and await self.confirm(tool, args))
