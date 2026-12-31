"""定时任务的值类型, 时间规则与载荷编解码.

时间规则支持四种:
- after: 延迟秒数 (一次性);
- at: 带显式偏移的 ISO 8601 时刻 (一次性);
- every: 固定间隔秒数, 至少 60 秒;
- cron: 五字段 Vixie 表达式, 默认按宿主本机时区解释.

所有落盘的 scheduled_at 是 UTC 的 RFC 3339 毫秒字符串. 重复规则在停机后只补投
最近一次到期的发生时点, 下一次发生时点直接跳到未来.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai.message import JsonValue

type TimingKind = Literal["after", "at", "every", "cron"]
type TaskStatus = Literal["active", "paused", "ended"]
type TargetKind = Literal["session", "new_once", "new"]

_TIMING_KINDS: frozenset[str] = frozenset(("after", "at", "every", "cron"))
_TARGET_KINDS: frozenset[str] = frozenset(("session", "new_once", "new"))
_STATUSES: frozenset[str] = frozenset(("active", "paused", "ended"))
TITLE_LIMIT = 120
MIN_EVERY_SECONDS = 60
HISTORY_LIMIT = 20
_CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekdays": "0 9 * * 1-5",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


class ScheduleError(ValueError):
    """输入或状态不合规; code 是稳定的机器码, message 给人看."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_instant(value: datetime) -> str:
    """把带时区的时刻收成 UTC 毫秒字符串."""
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_instant(value: str) -> datetime:
    """解析带显式偏移的 ISO 8601 时刻, 收成 UTC; 无时区或格式错抛 ScheduleError."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ScheduleError("invalid_time", f"不是合法的 ISO 8601 时刻: {value}") from error
    if parsed.tzinfo is None:
        raise ScheduleError("invalid_time", f"时刻必须带显式偏移 (Z 或 +08:00): {value}")
    return parsed.astimezone(UTC)


def _object(value: JsonValue, label: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ScheduleError("invalid_input", f"{label} 必须是对象")
    return value


def _text(data: dict[str, JsonValue], key: str, label: str) -> str:
    raw = data.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ScheduleError("invalid_input", f"{label} 必须是非空字符串")
    return raw.strip()


def _positive_int(raw: JsonValue, label: str) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise ScheduleError("invalid_input", f"{label} 必须是正整数")
    return raw


@dataclass(frozen=True, slots=True, kw_only=True)
class SchedulePrecheck:
    command: str
    timeout_seconds: int = 10

    @classmethod
    def from_payload(cls, value: JsonValue) -> SchedulePrecheck | None:
        if value is None:
            return None
        data = _object(value, "precheck")
        command = _text(data, "command", "precheck.command")
        timeout = _positive_int(data.get("timeout_seconds", 10), "precheck.timeout_seconds")
        if set(data) - {"command", "timeout_seconds"} or timeout > 300 or "\0" in command:
            raise ScheduleError(
                "invalid_input", "前置检查仅接受 command 和 1 至 300 秒的 timeout_seconds"
            )
        return cls(command=command, timeout_seconds=timeout)

    def to_payload(self) -> dict[str, JsonValue]:
        return {"command": self.command, "timeout_seconds": self.timeout_seconds}


def _zone(name: str | None) -> ZoneInfo | None:
    if name is None:
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ScheduleError("invalid_timing", f"无法识别时区 {name}") from error


@dataclass(frozen=True, slots=True, kw_only=True)
class ScheduleTiming:
    """一种时间规则. 只有 kind 对应的字段有值."""

    kind: TimingKind
    after_seconds: int | None = None
    at: str | None = None
    every_seconds: int | None = None
    expression: str | None = None
    timezone: str | None = None

    @classmethod
    def from_payload(cls, value: JsonValue) -> ScheduleTiming:
        data = _object(value, "timing")
        raw_kind = data.get("kind")
        if not isinstance(raw_kind, str) or raw_kind not in _TIMING_KINDS:
            raise ScheduleError("invalid_timing", "timing.kind 只能是 after, at, every 或 cron")
        kind = cast(TimingKind, raw_kind)
        allowed = {
            "after": {"kind", "after_seconds"},
            "at": {"kind", "at"},
            "every": {"kind", "every_seconds"},
            "cron": {"kind", "expression", "timezone"},
        }[kind]
        extra = sorted(set(data) - allowed)
        if extra:
            raise ScheduleError("invalid_timing", f"{kind} 不接受这些字段: {', '.join(extra)}")
        if kind == "after":
            return cls(
                kind=kind, after_seconds=_positive_int(data.get("after_seconds"), "after_seconds")
            )
        if kind == "at":
            at = _text(data, "at", "at")
            parse_instant(at)
            return cls(kind=kind, at=at)
        if kind == "every":
            seconds = _positive_int(data.get("every_seconds"), "every_seconds")
            if seconds < MIN_EVERY_SECONDS:
                raise ScheduleError("invalid_timing", f"every_seconds 不能小于 {MIN_EVERY_SECONDS}")
            return cls(kind=kind, every_seconds=seconds)
        expression = _text(data, "expression", "expression")
        parse_cron(expression)
        timezone = _text(data, "timezone", "timezone") if "timezone" in data else None
        _zone(timezone)
        return cls(kind=kind, expression=expression, timezone=timezone)

    def to_payload(self) -> dict[str, JsonValue]:
        if self.kind == "after":
            return {"kind": "after", "after_seconds": self.after_seconds}
        if self.kind == "at":
            return {"kind": "at", "at": self.at}
        if self.kind == "every":
            return {"kind": "every", "every_seconds": self.every_seconds}
        payload: dict[str, JsonValue] = {"kind": "cron", "expression": self.expression}
        if self.timezone is not None:
            payload["timezone"] = self.timezone
        return payload

    def first_occurrence(self, now: datetime) -> datetime:
        """从 now 起算第一次发生时点."""
        if self.kind == "after":
            assert self.after_seconds is not None
            return now + timedelta(seconds=self.after_seconds)
        if self.kind == "at":
            assert self.at is not None
            at = parse_instant(self.at)
            if at <= now:
                raise ScheduleError("invalid_time", "at 必须位于未来")
            return at
        if self.kind == "every":
            assert self.every_seconds is not None
            return now + timedelta(seconds=self.every_seconds)
        assert self.expression is not None
        return cron_next_local(self.expression, now, self.timezone)

    def next_after_due(
        self, scheduled_at: datetime, now: datetime
    ) -> tuple[datetime, datetime | None]:
        """一个已到期的任务: 返回 (投递的发生时点, 下一次发生时刻或 None)."""
        if self.kind in ("after", "at"):
            return scheduled_at, None
        if self.kind == "every":
            assert self.every_seconds is not None
            interval = timedelta(seconds=self.every_seconds)
            if scheduled_at > now:
                return scheduled_at, scheduled_at
            steps = int((now - scheduled_at) // interval)
            occurrence = scheduled_at + interval * steps
            return occurrence, occurrence + interval
        assert self.expression is not None
        return _cron_advance(self.expression, scheduled_at, now, self.timezone)


@dataclass(frozen=True, slots=True, kw_only=True)
class ScheduleTarget:
    """投递目标: 已有会话 (路径或会话 id), 只建一次的会话, 或每次新建."""

    kind: TargetKind = "new_once"
    session_path: str | None = None
    session_id: str | None = None
    cwd: str | None = None

    @classmethod
    def from_payload(cls, value: JsonValue) -> ScheduleTarget:
        if value is None:
            return cls()
        data = _object(value, "target")
        raw_kind = data.get("kind", "new_once")
        if not isinstance(raw_kind, str) or raw_kind not in _TARGET_KINDS:
            raise ScheduleError("invalid_target", "target.kind 只能是 session, new_once 或 new")
        kind = cast(TargetKind, raw_kind)
        extra = sorted(set(data) - {"kind", "session_path", "session_id", "cwd"})
        if extra:
            raise ScheduleError("invalid_target", f"target 不接受这些字段: {', '.join(extra)}")
        session_path = data.get("session_path")
        session_id = data.get("session_id")
        cwd = data.get("cwd")
        if session_path is not None and (
            not isinstance(session_path, str) or not session_path.strip()
        ):
            raise ScheduleError("invalid_target", "session_path 必须是非空字符串")
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            raise ScheduleError("invalid_target", "session_id 必须是非空字符串")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
            raise ScheduleError("invalid_target", "cwd 必须是非空字符串")
        if kind == "session" and session_path is None and session_id is None:
            raise ScheduleError("invalid_target", "session 目标必须给出 session_path 或 session_id")
        if session_path is not None:
            session_path = session_path.strip()
        if session_id is not None:
            session_id = session_id.strip()
        if cwd is not None:
            cwd = cwd.strip()
        return cls(kind=kind, session_path=session_path, session_id=session_id, cwd=cwd)

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {"kind": self.kind}
        if self.session_path is not None:
            payload["session_path"] = self.session_path
        if self.session_id is not None:
            payload["session_id"] = self.session_id
        if self.cwd is not None:
            payload["cwd"] = self.cwd
        return payload


@dataclass(frozen=True, slots=True, kw_only=True)
class ScheduledTask:
    id: str
    title: str
    prompt: str
    timing: ScheduleTiming
    scheduled_at: str
    target: ScheduleTarget
    status: TaskStatus = "active"
    created_at: str = ""
    updated_at: str = ""
    last_delivery: dict[str, JsonValue] | None = None
    precheck: SchedulePrecheck | None = None
    history: tuple[dict[str, JsonValue], ...] = ()

    @property
    def scheduled_dt(self) -> datetime:
        return parse_instant(self.scheduled_at)

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "id": self.id,
            "title": self.title,
            "prompt": self.prompt,
            "timing": self.timing.to_payload(),
            "scheduled_at": self.scheduled_at,
            "target": self.target.to_payload(),
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.precheck is not None:
            payload["precheck"] = self.precheck.to_payload()
        if self.history:
            payload["history"] = list(self.history)
        if self.last_delivery is not None:
            payload["last_delivery"] = self.last_delivery
        return payload

    @classmethod
    def from_payload(cls, value: JsonValue) -> ScheduledTask:
        data = _object(value, "task")
        task_id = _text(data, "id", "id")
        title = _text(data, "title", "title")
        if len(title) > TITLE_LIMIT:
            raise ScheduleError("invalid_input", f"title 至多 {TITLE_LIMIT} 字符")
        prompt = _text(data, "prompt", "prompt")
        timing = ScheduleTiming.from_payload(data.get("timing"))
        scheduled_at = format_instant(parse_instant(_text(data, "scheduled_at", "scheduled_at")))
        target = ScheduleTarget.from_payload(data.get("target"))
        raw_status = data.get("status", "active")
        if not isinstance(raw_status, str) or raw_status not in _STATUSES:
            raise ScheduleError("invalid_task", "status 不合法")
        created_at = _optional_text(data, "created_at")
        updated_at = _optional_text(data, "updated_at")
        history = data.get("history", [])
        if not isinstance(history, list):
            raise ScheduleError("invalid_task", "history 必须是列表")
        last = data.get("last_delivery")
        if last is not None and not isinstance(last, dict):
            raise ScheduleError("invalid_task", "last_delivery 必须是对象")
        return cls(
            id=task_id,
            title=title,
            prompt=prompt,
            timing=timing,
            scheduled_at=scheduled_at,
            target=target,
            status=cast(TaskStatus, raw_status),
            created_at=created_at,
            updated_at=updated_at,
            history=tuple(_object(entry, "history") for entry in history[-HISTORY_LIMIT:]),
            precheck=SchedulePrecheck.from_payload(data.get("precheck")),
            last_delivery=cast(dict[str, JsonValue] | None, last),
        )


def _optional_text(data: dict[str, JsonValue], key: str) -> str:
    raw = data.get(key, "")
    if not isinstance(raw, str):
        raise ScheduleError("invalid_task", f"{key} 必须是字符串")
    return raw


@dataclass(frozen=True, slots=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    day_restricted: bool
    weekday_restricted: bool


def _parse_field(
    raw: str, low: int, high: int, allow_seven: bool = False
) -> tuple[frozenset[int], bool]:
    values: set[int] = set()
    restricted = raw != "*" and not raw.startswith("*/")
    for part in raw.split(","):
        if not part:
            raise ScheduleError("invalid_timing", f"cron 字段有空项: {raw}")
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) <= 0:
                raise ScheduleError("invalid_timing", f"cron 步长不合法: {part}")
            step = int(step_text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start_text, _, end_text = base.partition("-")
            if not start_text.isdigit() or not end_text.isdigit():
                raise ScheduleError("invalid_timing", f"cron 范围不合法: {part}")
            start, end = int(start_text), int(end_text)
        elif base.isdigit():
            if step_text:
                raise ScheduleError("invalid_timing", f"cron 单值后不能跟步长: {part}")
            start = end = int(base)
        else:
            raise ScheduleError("invalid_timing", f"cron 字段不合法: {part}")
        if start < low or end > high or start > end:
            raise ScheduleError("invalid_timing", f"cron 值超出范围: {part}")
        for value in range(start, end + 1, step):
            values.add(0 if allow_seven and value == 7 else value)
    return frozenset(values), restricted


@lru_cache(maxsize=128)
def parse_cron(expression: str) -> CronSpec:
    """解析五字段 Vixie cron (分 时 日 月 周); 失败抛 ScheduleError."""
    fields = _CRON_ALIASES.get(expression, expression).split()
    if len(fields) != 5:
        raise ScheduleError("invalid_timing", "cron 必须是五个字段: 分 时 日 月 周")
    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    days, day_restricted = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12)
    weekdays, weekday_restricted = _parse_field(fields[4], 0, 7, allow_seven=True)
    return CronSpec(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        day_restricted=day_restricted,
        weekday_restricted=weekday_restricted,
    )


def _day_matches(spec: CronSpec, day: datetime) -> bool:
    if day.month not in spec.months:
        return False
    dom_ok = day.day in spec.days
    # Python weekday(): 周一 0; cron 周日 0, 周一 1.
    dow = (day.weekday() + 1) % 7
    dow_ok = dow in spec.weekdays
    if spec.day_restricted and spec.weekday_restricted:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def _cron_next_naive(
    spec: CronSpec, after: datetime, horizon_days: int = 366 * 5
) -> datetime | None:
    """在无时区的本地墙钟上找严格晚于 after 的下一次发生."""
    start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.replace(hour=0, minute=0)
    hour_list = sorted(spec.hours)
    minute_list = sorted(spec.minutes)
    for _ in range(horizon_days + 1):
        if _day_matches(spec, day):
            for hour in hour_list:
                for minute in minute_list:
                    candidate = day.replace(hour=hour, minute=minute)
                    if candidate >= start:
                        return candidate
        day += timedelta(days=1)
    return None


def cron_next_local(expression: str, now_utc: datetime, timezone: str | None = None) -> datetime:
    next_time = cron_next(expression, now_utc, timezone)
    if next_time is None:
        raise ScheduleError("invalid_timing", "cron 规则没有可表示的未来发生时点")
    return next_time


def cron_next(expression: str, after: datetime, timezone: str | None = None) -> datetime | None:
    """跳过夏令时缺失的分钟。回拨时同一墙钟时刻只触发第一次。"""
    spec = parse_cron(expression)
    zone = _zone(timezone)
    after = after.astimezone(UTC)
    cursor = after.astimezone(zone).replace(tzinfo=None)
    while (candidate := _cron_next_naive(spec, cursor)) is not None:
        instant = candidate.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if instant > after and instant.astimezone(zone).replace(tzinfo=None) == candidate:
            return instant
        cursor = candidate
    return None


def _cron_advance(
    expression: str, scheduled_at: datetime, now: datetime, timezone: str | None
) -> tuple[datetime, datetime | None]:
    """已到期的 cron 任务: 找最近一次到期时点与下一次未来时点."""
    occurrence = scheduled_at
    current = scheduled_at
    for _ in range(10000):
        nxt = cron_next(expression, current, timezone)
        if nxt is None:
            return occurrence, None
        if nxt > now:
            return occurrence, nxt
        occurrence = nxt
        current = nxt
    # 停机很久: 直接从 now 之后求下一次, 不发生逐次补齐.
    next_from_now = cron_next(expression, now, timezone)
    return occurrence, next_from_now


def validate_title(title: str) -> str:
    """标题去空白并校验长度."""
    cleaned = title.strip()
    if not cleaned:
        raise ScheduleError("invalid_input", "title 不能为空")
    if len(cleaned) > TITLE_LIMIT:
        raise ScheduleError("invalid_input", f"title 至多 {TITLE_LIMIT} 字符")
    return cleaned


__all__ = (
    "MIN_EVERY_SECONDS",
    "TITLE_LIMIT",
    "CronSpec",
    "ScheduleError",
    "SchedulePrecheck",
    "ScheduleTarget",
    "ScheduleTiming",
    "ScheduledTask",
    "TargetKind",
    "TaskStatus",
    "TimingKind",
    "cron_next",
    "cron_next_local",
    "format_instant",
    "parse_cron",
    "parse_instant",
    "utc_now",
    "validate_title",
)
