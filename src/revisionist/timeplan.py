import hashlib
import os
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import pairwise

from revisionist.errors import RevisionistError
from revisionist.gitio import Ident
from revisionist.history import Commit, Tag
from revisionist.policy import Interval, Policy

SEARCH_DAYS = 366


class PlanError(RevisionistError):
    pass


@dataclass(frozen=True)
class Stamp:
    timestamp: int
    offset: bytes

    def encode(self) -> bytes:
        return b"%d %s" % (self.timestamp, self.offset)


@dataclass(frozen=True)
class CommitDates:
    author: Stamp
    committer: Stamp


@dataclass(frozen=True)
class TimePlan:
    commits: dict[str, CommitDates] = field(default_factory=dict)
    tags: dict[bytes, Stamp] = field(default_factory=dict)


def plan(commits: Sequence[Commit], tags: Sequence[Tag], policy: Policy) -> TimePlan:
    if not commits:
        return TimePlan()
    cap = max(
        [c.author.timestamp for c in commits]
        + [c.committer.timestamp for c in commits]
        + [t.tagger.timestamp for t in tags if t.tagger]
    )
    committed = dict(zip((c.oid for c in commits), _committer_times(commits, policy, cap)))
    dates = {
        c.oid: CommitDates(
            _stamp(policy, _author_time(c, committed[c.oid], policy), c.author),
            _stamp(policy, committed[c.oid], c.committer),
        )
        for c in commits
    }
    tagged = {
        os.fsencode(t.name): _stamp(
            policy, _tagger_time(t, committed[t.target], cap, policy), t.tagger
        )
        for t in tags
        if t.tagger
    }
    return TimePlan(dates, tagged)


def _stamp(policy: Policy, timestamp: int, ident: Ident) -> Stamp:
    if policy.offset == "keep":
        return Stamp(timestamp, ident.offset)
    if policy.offset == "zone":
        return Stamp(timestamp, policy.zone_offset(timestamp))
    return Stamp(timestamp, policy.offset.encode())


def _committer_times(commits: Sequence[Commit], policy: Policy, cap: int) -> list[int]:
    originals = [c.committer.timestamp for c in commits]
    keys = [c.oid for c in commits]
    placed: list[int] = []
    for day, count in _level(_assign_days(originals, policy, cap), policy, cap):
        start = len(placed)
        low = placed[-1] + 1 if placed else None
        region = _clip(policy.intervals(day), low, cap)
        block = slice(start, start + count)
        times = _place_block(originals[block], keys[block], region, policy)
        if times is None:
            raise PlanError(f"allowed time on {day} cannot hold its {count} commit(s)")
        placed += times
    return placed


def _assign_days(originals: list[int], policy: Policy, cap: int) -> list[date]:
    days: list[date] = []
    for ts in originals:
        day = policy.local_date(ts)
        if days:
            day = max(day, days[-1])
        if not _capacity(policy, day, cap):
            if days:
                found = _search(policy, cap, day, -1, days[-1])
            else:
                found = _search(policy, cap, day, 1) or _search(policy, cap, day, -1)
            if found is None:
                raise PlanError(f"no allowed time within a year of {day}; check the [time] policy")
            day = found
        days.append(day)
    return days


def _level(days: list[date], policy: Policy, cap: int) -> list[tuple[date, int]]:
    counts: dict[date, int] = {}
    for day in days:
        counts[day] = counts.get(day, 0) + 1
    blocks: list[list] = []
    carry = 0
    for day, count in counts.items():
        while carry:
            after = _search(policy, cap, blocks[-1][0], 1)
            if after is None or after >= day:
                break
            carry = _take(blocks, after, carry, policy, cap)
        carry = _take(blocks, day, count + carry, policy, cap)
    while carry and (after := _search(policy, cap, blocks[-1][0], 1)):
        carry = _take(blocks, after, carry, policy, cap)
    index = len(blocks) - 1
    while carry:
        day, count = blocks[index]
        room = min(carry, _capacity(policy, day, cap) - count)
        blocks[index][1] += room
        carry -= room
        if not carry:
            break
        floor = blocks[index - 1][0] + timedelta(days=1) if index else None
        before = _search(policy, cap, day, -1, floor)
        if before is not None:
            blocks.insert(index, [before, 0])
        elif index:
            index -= 1
        else:
            raise PlanError(f"no allowed time within a year before {day}; check the [time] policy")
    return [(day, count) for day, count in blocks if count]


def _take(blocks: list[list], day: date, count: int, policy: Policy, cap: int) -> int:
    taken = min(count, _capacity(policy, day, cap))
    blocks.append([day, taken])
    return count - taken


def _search(
    policy: Policy, cap: int, day: date, step: int, floor: date | None = None
) -> date | None:
    if step > 0:
        limit = policy.local_date(cap)
    else:
        limit = floor if floor is not None else day - timedelta(days=SEARCH_DAYS)
    while True:
        day += timedelta(days=step)
        if (day > limit) if step > 0 else (day < limit):
            return None
        if _capacity(policy, day, cap):
            return day


def _capacity(policy: Policy, day: date, cap: int) -> int:
    return _size(_clip(policy.intervals(day), None, cap))


def _clip(intervals: Sequence[Interval], low: int | None, high: int | None) -> list[Interval]:
    clipped = []
    for start, end in intervals:
        start = start if low is None else max(start, low)
        end = end if high is None else min(end, high + 1)
        if start < end:
            clipped.append((start, end))
    return clipped


def _size(intervals: Sequence[Interval]) -> int:
    return sum(end - start for start, end in intervals)


def _place_block(
    originals: list[int], keys: list[str], region: list[Interval], policy: Policy
) -> list[int] | None:
    inside = [i for i, ts in enumerate(originals) if any(s <= ts < e for s, e in region)]
    anchors = [inside[i] for i in _increasing([originals[i] for i in inside])]
    times = _fill(originals, keys, region, anchors, policy)
    return _fill(originals, keys, region, [], policy) if times is None else times


def _increasing(values: list[int]) -> list[int]:
    tails: list[int] = []
    ends: list[int] = []
    previous = [-1] * len(values)
    for index, value in enumerate(values):
        position = bisect_left(tails, value)
        if position:
            previous[index] = ends[position - 1]
        if position == len(tails):
            tails.append(value)
            ends.append(index)
        else:
            tails[position] = value
            ends[position] = index
    chain = []
    index = ends[-1] if ends else -1
    while index >= 0:
        chain.append(index)
        index = previous[index]
    return chain[::-1]


def _fill(
    originals: list[int],
    keys: list[str],
    region: list[Interval],
    anchors: list[int],
    policy: Policy,
) -> list[int] | None:
    times = list(originals)
    bounds = [-1, *anchors, len(originals)]
    for left, right in pairwise(bounds):
        if right - left < 2:
            continue
        before = originals[left] if left >= 0 else None
        after = originals[right] if right < len(originals) else None
        span = _clip(
            region,
            None if before is None else before + 1,
            None if after is None else after - 1,
        )
        placed = _spread(
            originals[left + 1 : right], keys[left + 1 : right], before, after, span, policy
        )
        if placed is None:
            return None
        times[left + 1 : right] = placed
    return times


def _spread(
    originals: list[int],
    keys: list[str],
    before: int | None,
    after: int | None,
    span: list[Interval],
    policy: Policy,
) -> list[int] | None:
    size = _size(span)
    if size < len(originals):
        return None
    weights = _weights(originals, before, after)
    total = sum(weights)
    positions = []
    cumulative = 0
    for weight, key in zip(weights, keys):
        cumulative += weight
        base = min(size * cumulative // total, size - 1)
        low, high = _virtual_interval(span, base)
        shift = _draw(policy, "committer", key, 2 * policy.jitter) - policy.jitter
        positions.append(min(max(base + shift, low), high - 1))
    return [_real(span, position) for position in _ordered(positions, size)]


def _weights(originals: list[int], before: int | None, after: int | None) -> list[int]:
    gaps = [b - a for a, b in pairwise(originals)]
    head = None if before is None else originals[0] - before
    tail = None if after is None else after - originals[-1]
    known = [gap for gap in (head, *gaps, tail) if gap is not None]
    if any(gap <= 0 for gap in known):
        return [1] * (len(originals) + 1)
    fill = sum(known) // len(known) if known else 1
    return [fill if head is None else head, *gaps, fill if tail is None else tail]


def _virtual_interval(span: list[Interval], position: int) -> tuple[int, int]:
    offset = 0
    for start, end in span:
        if position < offset + end - start:
            return offset, offset + end - start
        offset += end - start
    raise AssertionError("position outside span")


def _real(span: list[Interval], position: int) -> int:
    for start, end in span:
        if position < end - start:
            return start + position
        position -= end - start
    raise AssertionError("position outside span")


def _ordered(positions: list[int], size: int) -> list[int]:
    ordered: list[int] = []
    for position in positions:
        ordered.append(max(position, ordered[-1] + 1 if ordered else 0))
    for index in reversed(range(len(ordered))):
        ceiling = ordered[index + 1] - 1 if index + 1 < len(ordered) else size - 1
        ordered[index] = min(ordered[index], ceiling)
    return ordered


def _draw(policy: Policy, role: str, key: str, spread: int) -> int:
    digest = hashlib.sha256(f"{policy.seed}:{role}:{key}".encode()).digest()
    return int.from_bytes(digest[:8]) % (spread + 1)


def _author_time(commit: Commit, committed: int, policy: Policy) -> int:
    original = commit.author.timestamp
    if original == commit.committer.timestamp:
        return committed
    if original <= committed and policy.is_allowed(original):
        return original
    return _nearest(policy, original, None, committed, "author", commit.oid)


def _tagger_time(tag: Tag, target: int, cap: int, policy: Policy) -> int:
    assert tag.tagger is not None
    original = tag.tagger.timestamp
    if target <= original <= cap and policy.is_allowed(original):
        return original
    return _nearest(policy, original, target, cap, "tagger", tag.oid)


def _nearest(policy: Policy, target: int, low: int | None, high: int, role: str, key: str) -> int:
    point = min(target if low is None else max(target, low), high)
    after = policy.first_allowed(point, high)
    floor = low
    if after is not None:
        reach = point - (after - point)
        floor = reach if floor is None else max(floor, reach)
    before = None if floor is None else policy.last_allowed(floor, point)
    if before is not None and (after is None or point - before <= after - point):
        chosen = before
    elif after is not None:
        chosen = after
    else:
        raise PlanError(f"no allowed time for the {role} date of {key}")
    interval = policy.containing(chosen)
    assert interval is not None
    shift = _draw(policy, role, key, policy.jitter)
    if chosen < target:
        return max(chosen - shift, interval[0], interval[0] if low is None else low)
    if chosen > target:
        return min(chosen + shift, interval[1] - 1, high)
    return chosen
