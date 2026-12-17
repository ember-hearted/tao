import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, field
from time import time_ns
from typing import Any, Literal, Protocol


@dataclass(frozen=True, slots=True, kw_only=True)
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost_total: float = 0

    @property
    def total_tokens(self):
        return self.input + self.output + self.cache_read + self.cache_write


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    id: str
    name: str
    arguments: dict
    arguments_error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Message:
    role: Literal["system", "user", "assistant", "toolResult"]
    content: str
    images: tuple[str, ...] = ()
    calls: tuple[ToolCall, ...] = ()
    source: Literal["user", "schedule", "im"] | None = None
    source_id: str | None = None
    tool_call_id: str = ""
    tool_name: str = ""
    is_error: bool = False
    timestamp: int = field(default_factory=lambda: time_ns() // 1000000)

    @classmethod
    def decode(cls, row):
        return cls(
            **{
                **row,
                "images": tuple(row.get("images", ())),
                "calls": tuple(ToolCall(**c) for c in row.get("calls", ())),
            }
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Tool:
    name: str
    description: str
    parameters: dict
    read_only: bool
    execute: Callable[[dict, Callable], Awaitable[Any]]
    sequential: bool = False

    category: Literal["read", "write", "exec"] | None = None
    prompt_snippet: str = ""

    def __post_init__(self):
        if self.category is None:
            object.__setattr__(self, "category", "read" if self.read_only else "write")
        if (
            self.category not in ("read", "write", "exec")
            or (self.category == "read") is not self.read_only
        ):
            raise ValueError("invalid tool category")

    def declaration(self):
        return dict(
            name=self.name, description=self.description, parameters=self.parameters
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Request:
    messages: tuple[Message, ...]
    tools: tuple[dict, ...] = ()
    max_tokens: int = 2048
    temperature: float | None = None
    thinking_level: str | None = None
    session_id: str = ""
    api_key: str | None = field(default=None, repr=False)

    def estimate(self):
        text = json.dumps(
            [
                [{**asdict(m), "images": len(m.images)} for m in self.messages],
                self.tools,
            ],
            ensure_ascii=False,
        )
        return (
            sum(1 if c.isascii() else 4 for c in text) // 3
            + 1
            + sum(1600 * len(m.images) for m in self.messages)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Chunk:
    images: tuple[str, ...] = ()
    text: str = ""
    thinking: str = ""
    calls: tuple[ToolCall, ...] = ()
    usage: Usage | None = None
    finish: str = ""


class Provider(Protocol):
    def __call__(self, request: Request) -> AsyncIterator[Chunk]: ...
