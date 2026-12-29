"""Per-turn activity snapshots for hosted IM sessions."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from .model import (
    ImActivity,
    ImActivityChange,
    ImMessage,
    ImReasoningSegment,
    ImSegment,
    ImSessionRecord,
    ImSessionStatus,
    ImTextSegment,
    ImToolSegment,
)

ACTIVITY_PREVIEW_CHARS = 2000


def _now_ms() -> int:
    return int(time.time() * 1000)


class ImActivityDeps(Protocol):
    def hosted(self, session_id: str) -> ImSessionRecord | None: ...

    def trigger(self, session_id: str) -> ImMessage | None: ...


@dataclass(slots=True)
class _Turn:
    session: ImSessionRecord
    turn: int
    status: ImSessionStatus
    segments: list[ImSegment]
    trigger: ImMessage | None
    started_at: int
    updated_at: int
    disposed: bool = False
    error: str | None = None


def _preview(text: str) -> str:
    if len(text) <= ACTIVITY_PREVIEW_CHARS:
        return text
    return text[:ACTIVITY_PREVIEW_CHARS] + "…"


class ImActivityTracker:
    def __init__(
        self,
        deps: ImActivityDeps,
        *,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self._deps = deps
        self._clock = clock
        self._turns: dict[str, _Turn] = {}
        self._listeners: list[Callable[[ImActivity, ImActivityChange], None]] = []

    def on_activity(
        self,
        listener: Callable[[ImActivity, ImActivityChange], None],
    ) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def current(self, session_id: str) -> ImActivity | None:
        turn = self._turns.get(session_id)
        return None if turn is None else self._snapshot(turn)

    def running(self, session_id: str) -> bool:
        turn = self._turns.get(session_id)
        return turn is not None and turn.status == "running"

    def turn_started(self, session_id: str, turn: int) -> None:
        self._open(session_id, turn)

    def text_delta(self, session_id: str, delta: str) -> None:
        if delta:
            self._append(session_id, "text", delta)

    def reasoning_delta(self, session_id: str, delta: str) -> None:
        if delta:
            self._append(session_id, "reasoning", delta)

    def tool_call(
        self,
        session_id: str,
        turn: int,
        call_id: str,
        name: str,
        args: str,
    ) -> None:
        current = self._open(session_id, turn)
        if current is None:
            return
        current.segments.append(
            ImToolSegment(
                call_id=call_id,
                name=name,
                args=_preview(args),
            )
        )
        self._emit(current, "tool")

    def tool_result(
        self,
        session_id: str,
        turn: int,
        call_id: str,
        result: str,
        *,
        is_error: bool = False,
    ) -> None:
        current = self._open(session_id, turn)
        if current is None:
            return
        for index in range(len(current.segments) - 1, -1, -1):
            segment = current.segments[index]
            if isinstance(segment, ImToolSegment) and segment.call_id == call_id:
                current.segments[index] = ImToolSegment(
                    call_id=segment.call_id,
                    name=segment.name,
                    args=segment.args,
                    status="error" if is_error else "done",
                    result=_preview(result),
                )
                self._emit(current, "tool")
                return

    def fail(self, session_id: str, turn: int, error: str) -> None:
        current = self._turns.get(session_id)
        if current is None or current.turn != turn:
            return
        current.error = error

    def idle(self, session_id: str) -> None:
        current = self._turns.get(session_id)
        if current is not None and current.status == "running":
            self._finish(current, "done")

    def settle(
        self,
        session_id: str,
        turn: int,
        reason: Literal["completed", "aborted", "error"],
        *,
        disposed: bool = False,
        error: str | None = None,
    ) -> None:
        current = self._turns.get(session_id)
        if current is None or current.turn != turn:
            return
        if error is not None:
            current.error = error
        elif reason == "error":
            current.error = current.error or "turn failed"
        if reason == "aborted" and disposed:
            current.disposed = True
        status: ImSessionStatus = (
            "cancelled" if reason == "aborted" else "error" if reason == "error" else "done"
        )
        self._finish(current, status)

    def forget(self, session_id: str) -> None:
        self._turns.pop(session_id, None)

    def _open(self, session_id: str, turn: int) -> _Turn | None:
        record = self._deps.hosted(session_id)
        if record is None:
            return None
        known = self._turns.get(session_id)
        if known is not None and known.turn == turn:
            return known
        if known is not None:
            self._finish(known, "done")
        now = self._clock()
        opened = _Turn(
            session=record,
            turn=turn,
            status="running",
            segments=[],
            trigger=self._deps.trigger(session_id),
            started_at=now,
            updated_at=now,
        )
        self._turns[session_id] = opened
        self._emit(opened, "start")
        return opened

    def _append(self, session_id: str, kind: Literal["text", "reasoning"], delta: str) -> None:
        current = self._turns.get(session_id)
        if current is None:
            return
        last = current.segments[-1] if current.segments else None
        if kind == "text":
            if isinstance(last, ImTextSegment):
                current.segments[-1] = ImTextSegment(text=last.text + delta)
            else:
                current.segments.append(ImTextSegment(text=delta))
        elif isinstance(last, ImReasoningSegment):
            current.segments[-1] = ImReasoningSegment(text=last.text + delta)
        else:
            current.segments.append(ImReasoningSegment(text=delta))
        self._emit(current, "delta")

    def _finish(self, turn: _Turn, status: ImSessionStatus) -> None:
        if turn.status != "running":
            return
        turn.status = status
        self._emit(turn, "end")

    def _emit(self, turn: _Turn, change: ImActivityChange) -> None:
        turn.updated_at = self._clock()
        activity = self._snapshot(turn)
        for listener in list(self._listeners):
            listener(activity, change)

    @staticmethod
    def _snapshot(turn: _Turn) -> ImActivity:
        return ImActivity(
            session=turn.session,
            turn=turn.turn,
            status=turn.status,
            segments=tuple(turn.segments),
            started_at=turn.started_at,
            updated_at=turn.updated_at,
            disposed=turn.disposed,
            trigger=turn.trigger,
            error=turn.error,
        )


__all__ = ("ACTIVITY_PREVIEW_CHARS", "ImActivityDeps", "ImActivityTracker")
