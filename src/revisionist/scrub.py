import re
from dataclasses import dataclass, field
from pathlib import Path

from revisionist.errors import RevisionistError

BINARY_WINDOW = 8192


class RuleError(RevisionistError):
    pass


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: bytes = field(repr=False)
    replacement: bytes = field(repr=False)
    regex: re.Pattern[bytes] | None = field(default=None, repr=False, compare=False)

    @property
    def is_regex(self) -> bool:
        return self.regex is not None


def literal_rule(rule_id: str, text: bytes, replacement: bytes) -> Rule:
    if not text:
        raise RuleError(f"rule {rule_id}: literal is empty")
    return Rule(rule_id, text, replacement)


def regex_rule(rule_id: str, pattern: bytes, replacement: bytes) -> Rule:
    try:
        regex = re.compile(pattern)
    except re.error as e:
        raise RuleError(f"rule {rule_id}: invalid regex: {e.msg} at position {e.pos}") from None
    if regex.match(b"") is not None:
        raise RuleError(f"rule {rule_id}: regex matches the empty string")
    return Rule(rule_id, pattern, replacement, regex)


def parse_rule_file(path: Path, default_replacement: bytes) -> list[Rule]:
    try:
        lines = path.read_bytes().split(b"\n")
    except FileNotFoundError:
        raise RuleError(f"rule file not found: {path}") from None
    rules = []
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip(b"\r")
        rule_id = f"{path.name}:{number}"
        replacement = default_replacement
        if b"==>" in line:
            line, replacement = line.rsplit(b"==>", 1)
        if line.startswith(b"regex:"):
            rules.append(regex_rule(rule_id, line[6:], replacement))
        elif line.startswith(b"glob:"):
            raise RuleError(f"rule {rule_id}: glob: rules are not supported")
        else:
            text = line.removeprefix(b"literal:")
            if text:
                rules.append(literal_rule(rule_id, text, replacement))
    return rules


@dataclass(frozen=True)
class RuleSet:
    rules: tuple[Rule, ...] = ()
    _ordered: tuple[Rule, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        literals = sorted((r for r in self.rules if not r.is_regex), key=lambda r: -len(r.pattern))
        regexes = [r for r in self.rules if r.is_regex]
        object.__setattr__(self, "_ordered", (*literals, *regexes))

    def __bool__(self) -> bool:
        return bool(self.rules)

    def scrub(self, data: bytes) -> tuple[bytes, dict[str, int]]:
        hits: dict[str, int] = {}
        for rule in self._ordered:
            data, count = _apply(rule, data)
            if count:
                hits[rule.id] = hits.get(rule.id, 0) + count
        return data, hits

    def matching(self, data: bytes) -> tuple[str, ...]:
        return tuple(
            rule.id
            for rule in self._ordered
            if (rule.regex.search(data) if rule.regex else rule.pattern in data)
        )


def _apply(rule: Rule, data: bytes) -> tuple[bytes, int]:
    if rule.regex is None:
        count = data.count(rule.pattern) if rule.pattern != rule.replacement else 0
        return (data.replace(rule.pattern, rule.replacement), count) if count else (data, 0)
    count = 0

    def replace(match: re.Match[bytes]) -> bytes:
        nonlocal count
        original = match.group()
        replacement = match.expand(rule.replacement) if original else original
        if replacement != original:
            count += 1
        return replacement

    scrubbed = rule.regex.sub(replace, data)
    return (scrubbed, count) if count else (data, 0)


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:BINARY_WINDOW]


def display(name: bytes, rules: RuleSet) -> str:
    text = rules.scrub(name)[0].decode("utf-8", "backslashreplace")
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def redact(text: str, rules: RuleSet) -> str:
    data = rules.scrub(text.encode("utf-8", "surrogateescape"))[0]
    return data.decode("utf-8", "backslashreplace")
