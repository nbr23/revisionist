import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from revisionist.errors import RevisionistError
from revisionist.gitio import EMPTY_BLOB, GITLINK_MODE
from revisionist.history import Commit


class PatternError(RevisionistError):
    pass


@dataclass(frozen=True)
class DroppedPath:
    path: bytes
    reason: str


@dataclass(frozen=True)
class PathMatcher:
    patterns: tuple[str, ...] = ()
    _regex: re.Pattern[bytes] | None = field(default=None, compare=False, repr=False)

    def matches(self, path: bytes) -> bool:
        return self._regex is not None and self._regex.fullmatch(path) is not None


def compile_patterns(patterns: Iterable[str]) -> PathMatcher:
    patterns = tuple(patterns)
    if not patterns:
        return PathMatcher()
    alternatives = "|".join(f"(?:{_translate(p)})" for p in patterns)
    regex = re.compile(f"(?:{alternatives})(?:/.*)?".encode(), re.DOTALL)
    return PathMatcher(patterns, regex)


def _translate(pattern: str) -> str:
    stripped = pattern.strip("/")
    if not stripped or "//" in stripped:
        raise PatternError(f"invalid path pattern {pattern!r}")
    segments = stripped.split("/")
    parts = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]*/)*")
        else:
            parts.append(_segment(segment) + ("" if last else "/"))
    return "".join(parts)


def _segment(segment: str) -> str:
    out = []
    i = 0
    while i < len(segment):
        char = segment[i]
        if char == "*":
            while i + 1 < len(segment) and segment[i + 1] == "*":
                i += 1
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = segment.find("]", i + 2)
            if end == -1:
                raise PatternError(f"unterminated character class in {segment!r}")
            body = segment[i + 1 : end]
            negate = body.startswith("!")
            body = body[1:] if negate else body
            escaped = body.replace("\\", "\\\\").replace("^", "\\^").replace("[", "\\[")
            out.append(f"[{'^/' if negate else ''}{escaped}]")
            i = end
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


def excluded_blobs(commits: Iterable[Commit], matcher: PathMatcher) -> frozenset[str]:
    blobs = {
        change.blob
        for commit in commits
        for change in commit.changes
        if change.status != "D" and change.mode != GITLINK_MODE and matcher.matches(change.path)
    }
    blobs.discard(EMPTY_BLOB)
    return frozenset(blobs)


def dropped_by_pattern(commits: Iterable[Commit], matcher: PathMatcher) -> dict[str, list[bytes]]:
    dropped: dict[str, list[bytes]] = {}
    for commit in commits:
        paths = [c.path for c in commit.changes if matcher.matches(c.path)]
        if paths:
            dropped[commit.oid] = paths
    return dropped
