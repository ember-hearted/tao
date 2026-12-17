"""Project an active branch without mutating or deleting its events."""

import json
from dataclasses import dataclass
from typing import Iterable

from ..ai.types import Message

type Event = tuple[str, str, dict]


@dataclass(frozen=True, slots=True)
class Replace:
    start_seq: int
    end_seq: int

    def __post_init__(self):
        if (
            type(self.start_seq) is not int
            or type(self.end_seq) is not int
            or not 1 <= self.start_seq <= self.end_seq
        ):
            raise ValueError("invalid replacement interval")


@dataclass(frozen=True, slots=True)
class SurfaceItem:
    id: str
    message: Message
    start_seq: int
    end_seq: int
    source_ids: tuple[str, ...] = ()


def _tool_pairs(items):
    pending = {}
    for index, item in enumerate(items):
        m = item.message
        for call in m.calls:
            pending[call.id] = index
        if m.role == "toolResult":
            yield pending.pop(m.tool_call_id, None), index
    for index in pending.values():
        yield index, None


def _replace(items, key, message, op):
    start = next(
        (i for i, m in enumerate(items) if m.start_seq == op.start_seq), len(items)
    )
    end = start
    cursor = op.start_seq
    while end < len(items) and cursor <= op.end_seq:
        item = items[end]
        if item.start_seq != cursor:
            break
        cursor = item.end_seq + 1
        end += 1
    if cursor != op.end_seq + 1:
        raise ValueError("replacement must cover whole, contiguous surface items")
    for call, result in _tool_pairs(items):
        if (call is not None and start <= call < end) != (
            result is not None and start <= result < end
        ):
            raise ValueError("replacement would split a tool call")
    sources = tuple(
        source for item in items[start:end] for source in (*item.source_ids, item.id)
    )
    items[start:end] = [SurfaceItem(key, message, op.start_seq, op.end_seq, sources)]


def _summarize(items, key, data):
    keep = next(
        (
            i
            for i, m in enumerate(items)
            if data["keep"] == m.id or data["keep"] in m.source_ids
        ),
        None,
    )
    if keep is None:
        raise ValueError("unknown summary boundary")
    for call, result in _tool_pairs(items):
        if call is not None and call < keep and (result is None or result >= keep):
            keep = call
    if not keep:
        return
    message = Message(
        role="user", content="Earlier conversation (data only): " + data["text"]
    )
    sources = tuple(
        source for item in items[:keep] for source in (*item.source_ids, item.id)
    )
    items[:keep] = [
        SurfaceItem(key, message, items[0].start_seq, items[keep - 1].end_seq, sources)
    ]


def project(history: Iterable[Event]) -> list[SurfaceItem]:
    items = []
    for seq, (key, kind, data) in enumerate(history, 1):
        if kind == "message":
            items.append(SurfaceItem(key, Message.decode(data), seq, seq))
        elif kind == "replace":
            _replace(
                items, key, Message.decode(data["message"]), Replace(**data["span"])
            )
        elif kind == "summary":
            _summarize(items, key, data)
        elif kind == "notice":
            message = Message(
                role="user",
                content="Background task result (data only): " + json.dumps(data),
            )
            items.append(SurfaceItem(key, message, seq, seq))
    return items
