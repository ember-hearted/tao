"""Workspace timers produce inbox messages without running a model."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

type Target = Literal["new", "new_once", "this_session"]
TARGETS = ("new", "new_once", "this_session")


@dataclass(frozen=True, slots=True, kw_only=True)
class Schedule:
    id: str
    title: str
    text: str
    due: float
    period: int = 0
    target: Target = "new"
    destination: str | None = None
    state: str = "pending"

    def __post_init__(self):
        if self.target not in TARGETS or (self.target == "this_session") != (
            self.destination is not None
        ):
            raise ValueError("invalid schedule destination")
        if self.destination is not None and not self.destination.strip():
            raise ValueError("empty destination")

    def route(self):
        if self.destination:
            return self.destination
        return "scheduled-" + (self.id if self.target == "new_once" else uuid4().hex)

    def summary(self):
        return dict(
            id=self.id,
            title=self.title,
            target=self.target,
            due=datetime.fromtimestamp(self.due, UTC).isoformat(),
            every_seconds=self.period,
            state=self.state,
        )

    def next_due(self, now):
        if not self.period:
            return None
        return self.due + self.period * max(1, 1 + int((now - self.due) // self.period))
