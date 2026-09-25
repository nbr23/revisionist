import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cache, cached_property
from importlib import resources
from zoneinfo import ZoneInfo

from revisionist.errors import RevisionistError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MODES = ("inside", "outside")
DAY = 86400
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
PROBE = 6 * 3600
UNITS = {"s": 1, "m": 60, "h": 3600}
CLOCK = re.compile(r"(\d\d):(\d\d)")
DURATION = re.compile(r"(\d+)([smh])")
OFFSET = re.compile(r"[+-](\d\d)(\d\d)")

type Interval = tuple[int, int]


class PolicyError(RevisionistError):
    pass


@dataclass(frozen=True)
class Policy:
    zone: str
    mode: str
    business_days: frozenset[int]
    business_hours: Interval
    active_hours: Interval
    allowed_days: frozenset[int]
    jitter: int = 0
    seed: int = 0
    offset: str = "keep"

    @cached_property
    def tz(self) -> ZoneInfo:
        return load_zone(self.zone)

    @cached_property
    def windows(self) -> tuple[tuple[Interval, ...], ...]:
        return tuple(self._windows(weekday) for weekday in range(7))

    @cached_property
    def _days(self) -> dict[date, tuple[Interval, ...]]:
        return {}

    def local(self, ts: int) -> datetime:
        return (EPOCH + timedelta(seconds=ts)).astimezone(self.tz)

    def local_date(self, ts: int) -> date:
        return self.local(ts).date()

    def is_allowed(self, ts: int) -> bool:
        local = self.local(ts)
        second = local.hour * 3600 + local.minute * 60 + local.second
        return any(start <= second < end for start, end in self.windows[local.weekday()])

    def intervals(self, day: date) -> tuple[Interval, ...]:
        found = self._days.get(day)
        if found is None:
            found = self._days[day] = self._intervals(day)
        return found

    def first_allowed(self, start: int, end: int) -> int | None:
        day, last = self.local_date(start), self.local_date(end)
        while day <= last:
            for low, high in self.intervals(day):
                if high > start and low <= end:
                    return max(low, start)
            day += timedelta(days=1)
        return None

    def last_allowed(self, start: int, end: int) -> int | None:
        day, first = self.local_date(end), self.local_date(start)
        while day >= first:
            for low, high in reversed(self.intervals(day)):
                if low <= end and high > start:
                    return min(high - 1, end)
            day -= timedelta(days=1)
        return None

    def containing(self, ts: int) -> Interval | None:
        for low, high in self.intervals(self.local_date(ts)):
            if low <= ts < high:
                return low, high
        return None

    def zone_offset(self, ts: int) -> bytes:
        seconds = self._offset(ts)
        minutes = abs(seconds) // 60
        return b"%s%02d%02d" % (b"-" if seconds < 0 else b"+", minutes // 60, minutes % 60)

    def _offset(self, ts: int) -> int:
        delta = self.local(ts).utcoffset()
        assert delta is not None
        return int(delta.total_seconds())

    def _windows(self, weekday: int) -> tuple[Interval, ...]:
        if weekday not in self.allowed_days:
            return ()
        start, end = self.active_hours
        if weekday not in self.business_days:
            return () if self.mode == "inside" else ((start, end),)
        open_, close = self.business_hours
        if self.mode == "inside":
            pieces = [(max(start, open_), min(end, close))]
        else:
            pieces = [(start, min(end, open_)), (max(start, close), end)]
        return tuple((low, high) for low, high in pieces if low < high)

    def _intervals(self, day: date) -> tuple[Interval, ...]:
        windows = self.windows[day.weekday()]
        if not windows:
            return ()
        midnight = (day - EPOCH.date()).days * DAY
        found: list[Interval] = []
        for start, end, offset in self._segments(midnight - DAY, midnight + 2 * DAY):
            for low, high in windows:
                first = max(start, midnight + low - offset)
                last = min(end, midnight + high - offset)
                if first < last:
                    found.append((first, last))
        merged: list[Interval] = []
        for first, last in found:
            if merged and first <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], last))
            else:
                merged.append((first, last))
        return tuple(merged)

    def _segments(self, low: int, high: int) -> list[tuple[int, int, int]]:
        segments = []
        start, offset = low, self._offset(low)
        cursor = low
        while cursor < high - 1:
            ahead = min(cursor + PROBE, high - 1)
            if self._offset(ahead) != offset:
                below, above = cursor, ahead
                while above - below > 1:
                    middle = (below + above) // 2
                    if self._offset(middle) == offset:
                        below = middle
                    else:
                        above = middle
                segments.append((start, above, offset))
                start, offset, ahead = above, self._offset(above), above
            cursor = ahead
        segments.append((start, high, offset))
        return segments


def build(
    zone: str,
    mode: str,
    business_days: Sequence[str] | None = None,
    business_hours: Sequence[str] | None = None,
    active_hours: Sequence[str] | None = None,
    allowed_days: Sequence[str] | None = None,
    jitter: str | None = None,
    seed: int | None = None,
    offset: str | None = None,
) -> Policy:
    load_zone(zone)
    if mode not in MODES:
        raise PolicyError(f"time.mode must be one of {', '.join(MODES)}")
    business = (
        frozenset(range(5)) if business_days is None else _days("business_days", business_days)
    )
    if allowed_days is not None:
        allowed = _days("allowed_days", allowed_days)
    else:
        allowed = business if mode == "inside" else frozenset(range(7))
    policy = Policy(
        zone=zone,
        mode=mode,
        business_days=business,
        business_hours=_hours("business_hours", business_hours, ("09:00", "18:00")),
        active_hours=_hours("active_hours", active_hours, ("00:00", "24:00")),
        allowed_days=allowed,
        jitter=0 if jitter is None else _duration(jitter),
        seed=seed or 0,
        offset="keep" if offset is None else _offset_mode(offset),
    )
    if not any(policy.windows):
        raise PolicyError("the time policy allows no time on any day")
    return policy


@cache
def _zone_names() -> frozenset[str]:
    return frozenset(resources.files("tzdata").joinpath("zones").read_text().split())


# Zones come from the pinned tzdata package, never the host database: allowed time decides
# output SHAs, so a different host database must not change them.
@cache
def load_zone(key: str) -> ZoneInfo:
    if key not in _zone_names():
        raise PolicyError(f"time.zone: unknown time zone {key!r}")
    with resources.files("tzdata.zoneinfo").joinpath(*key.split("/")).open("rb") as f:
        return ZoneInfo.from_file(f, key=key)


def _days(key: str, names: Sequence[str]) -> frozenset[int]:
    unknown = [name for name in names if name not in DAYS]
    if unknown:
        raise PolicyError(f"time.{key}: unknown day {unknown[0]!r}, expected {', '.join(DAYS)}")
    return frozenset(DAYS.index(name) for name in names)


def _hours(key: str, value: Sequence[str] | None, default: tuple[str, str]) -> Interval:
    value = default if value is None else value
    if len(value) != 2:
        raise PolicyError(f"time.{key} must be [start, end]")
    start, end = (_clock(key, text) for text in value)
    if start == DAY:
        raise PolicyError(f"time.{key}: 24:00 is only valid as an end")
    if start >= end:
        raise PolicyError(f"time.{key}: start must be before end")
    return start, end


def _clock(key: str, text: str) -> int:
    match = CLOCK.fullmatch(text)
    hours, minutes = (int(match[1]), int(match[2])) if match else (-1, -1)
    if not (0 <= hours <= 23 and 0 <= minutes <= 59) and (hours, minutes) != (24, 0):
        raise PolicyError(f"time.{key}: invalid time {text!r}, expected HH:MM")
    return hours * 3600 + minutes * 60


def _duration(text: str) -> int:
    match = DURATION.fullmatch(text)
    if not match:
        raise PolicyError(f"time.jitter: invalid duration {text!r}, expected e.g. 90s, 10m or 1h")
    return int(match[1]) * UNITS[match[2]]


def _offset_mode(text: str) -> str:
    match = OFFSET.fullmatch(text)
    if text in ("keep", "zone") or (match and int(match[1]) <= 23 and int(match[2]) <= 59):
        return text
    raise PolicyError(f"time.offset: invalid offset {text!r}, expected keep, zone or +HHMM")
