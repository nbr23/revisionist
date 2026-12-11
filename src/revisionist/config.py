import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from revisionist import policy
from revisionist.errors import RevisionistError
from revisionist.paths import PathMatcher, PatternError, compile_patterns
from revisionist.policy import Policy, PolicyError
from revisionist.scrub import (
    Rule,
    RuleError,
    RuleSet,
    literal_rule,
    parse_rule_file,
    regex_rule,
)

DEFAULT_REPLACEMENT = "***REMOVED***"
BINARY_MODES = ("fail", "skip")
METADATA_MODES = ("strip", "keep")


class ConfigError(RevisionistError):
    pass


@dataclass(frozen=True)
class SourceConfig:
    repo: Path
    branch: str | None


@dataclass(frozen=True)
class OutputConfig:
    repo: Path


@dataclass(frozen=True)
class PathsConfig:
    exclude: PathMatcher = field(default_factory=PathMatcher)
    follow_content: bool = True


@dataclass(frozen=True)
class ScrubConfig:
    rules: RuleSet = field(default_factory=RuleSet)
    replacement: bytes = DEFAULT_REPLACEMENT.encode()
    messages: bool = True
    binary: str = "fail"
    metadata: str = "strip"


@dataclass(frozen=True)
class TrufflehogConfig:
    enabled: bool = False
    report: Path | None = None
    run: bool = False
    verified_only: bool = False
    rescan: bool = True
    binary: str = "trufflehog"
    min_length: int = 8
    allow_composite: bool = False


@dataclass(frozen=True)
class MessagesConfig:
    overrides: Path | None = None


@dataclass(frozen=True)
class IdentityConfig:
    mailmap: Path | None = None


@dataclass(frozen=True)
class Config:
    path: Path
    source: SourceConfig
    output: OutputConfig
    paths: PathsConfig = field(default_factory=PathsConfig)
    scrub: ScrubConfig = field(default_factory=ScrubConfig)
    trufflehog: TrufflehogConfig = field(default_factory=TrufflehogConfig)
    time: Policy | None = None
    messages: MessagesConfig = field(default_factory=MessagesConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)


def load(path: Path) -> Config:
    path = path.resolve()
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError as e:
        raise ConfigError(f"config file not found: {path}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return parse(data, path)


def parse(data: dict[str, Any], path: Path) -> Config:
    base = path.parent
    _check_keys(
        data,
        "",
        {"source", "output", "paths", "scrub", "trufflehog", "time", "messages", "identity"},
    )
    source = _table(data, "source", required=True)
    _check_keys(source, "source", {"repo", "branch"})
    output = _table(data, "output", required=True)
    _check_keys(output, "output", {"repo"})
    config = Config(
        path=path,
        source=SourceConfig(
            repo=_path(base, _value(source, "source", "repo", str, required=True)),
            branch=_value(source, "source", "branch", str),
        ),
        output=OutputConfig(
            repo=_path(base, _value(output, "output", "repo", str, required=True)),
        ),
        paths=_paths(_table(data, "paths")),
        scrub=_scrub(_table(data, "scrub"), base),
        trufflehog=_trufflehog(data, base),
        time=_time(data),
        messages=_messages(_table(data, "messages"), base),
        identity=_identity(_table(data, "identity"), base),
    )
    _check_locations(config)
    return config


def _paths(table: dict[str, Any]) -> PathsConfig:
    _check_keys(table, "paths", {"exclude", "follow_content"})
    patterns = _strings(table, "paths", "exclude")
    follow = _value(table, "paths", "follow_content", bool)
    try:
        matcher = compile_patterns(patterns)
    except PatternError as e:
        raise ConfigError(f"paths.exclude: {e}") from e
    return PathsConfig(exclude=matcher, follow_content=True if follow is None else follow)


def _scrub(table: dict[str, Any], base: Path) -> ScrubConfig:
    _check_keys(
        table, "scrub", {"replacement", "rule_files", "messages", "binary", "metadata", "rules"}
    )
    default = _value(table, "scrub", "replacement", str)
    default = (DEFAULT_REPLACEMENT if default is None else default).encode()
    binary = _value(table, "scrub", "binary", str) or "fail"
    if binary not in BINARY_MODES:
        raise ConfigError(f"scrub.binary must be one of {', '.join(BINARY_MODES)}")
    metadata = _value(table, "scrub", "metadata", str) or "strip"
    if metadata not in METADATA_MODES:
        raise ConfigError(f"scrub.metadata must be one of {', '.join(METADATA_MODES)}")
    messages = _value(table, "scrub", "messages", bool)
    try:
        rules = [
            _inline_rule(entry, index, default)
            for index, entry in enumerate(_value(table, "scrub", "rules", list) or [])
        ]
        for name in _strings(table, "scrub", "rule_files"):
            rules += parse_rule_file(_path(base, name), default)
    except RuleError as e:
        raise ConfigError(str(e)) from None
    ids = [rule.id for rule in rules]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ConfigError(f"duplicate scrub rule id: {', '.join(duplicates)}")
    reserved = sorted(i for i in ids if i.startswith("trufflehog:"))
    if reserved:
        raise ConfigError(f"scrub rule ids starting with trufflehog: are reserved: {reserved[0]}")
    return ScrubConfig(
        rules=RuleSet(tuple(rules)),
        replacement=default,
        messages=True if messages is None else messages,
        binary=binary,
        metadata=metadata,
    )


def _trufflehog(data: dict[str, Any], base: Path) -> TrufflehogConfig:
    if "trufflehog" not in data:
        return TrufflehogConfig()
    table = _table(data, "trufflehog")
    section = "trufflehog"
    _check_keys(
        table,
        section,
        {"report", "run", "verified_only", "rescan", "binary", "min_length", "allow_composite"},
    )
    defaults = TrufflehogConfig()
    report = _value(table, section, "report", str)
    min_length = _value(table, section, "min_length", int)
    if min_length is not None and min_length < 1:
        raise ConfigError("trufflehog.min_length must be at least 1")

    def flag(key: str, default: bool) -> bool:
        value = _value(table, section, key, bool)
        return default if value is None else value

    return TrufflehogConfig(
        enabled=True,
        report=_path(base, report) if report else None,
        run=flag("run", defaults.run),
        verified_only=flag("verified_only", defaults.verified_only),
        rescan=flag("rescan", defaults.rescan),
        binary=_value(table, section, "binary", str) or defaults.binary,
        min_length=defaults.min_length if min_length is None else min_length,
        allow_composite=flag("allow_composite", defaults.allow_composite),
    )


def _time(data: dict[str, Any]) -> Policy | None:
    if "time" not in data:
        return None
    table = _table(data, "time")
    section = "time"
    _check_keys(
        table,
        section,
        {
            "zone",
            "mode",
            "business_days",
            "business_hours",
            "active_hours",
            "allowed_days",
            "jitter",
            "seed",
            "offset",
        },
    )

    def strings(key: str) -> tuple[str, ...] | None:
        return _strings(table, section, key) if key in table else None

    zone = _value(table, section, "zone", str, required=True)
    mode = _value(table, section, "mode", str, required=True)
    assert zone is not None and mode is not None
    try:
        return policy.build(
            zone=zone,
            mode=mode,
            business_days=strings("business_days"),
            business_hours=strings("business_hours"),
            active_hours=strings("active_hours"),
            allowed_days=strings("allowed_days"),
            jitter=_value(table, section, "jitter", str),
            seed=_value(table, section, "seed", int),
            offset=_value(table, section, "offset", str),
        )
    except PolicyError as e:
        raise ConfigError(str(e)) from None


def _messages(table: dict[str, Any], base: Path) -> MessagesConfig:
    _check_keys(table, "messages", {"overrides"})
    overrides = _value(table, "messages", "overrides", str)
    return MessagesConfig(overrides=_path(base, overrides) if overrides else None)


def _identity(table: dict[str, Any], base: Path) -> IdentityConfig:
    _check_keys(table, "identity", {"mailmap"})
    name = _value(table, "identity", "mailmap", str)
    if not name:
        return IdentityConfig()
    mailmap = _path(base, name)
    if not mailmap.is_file():
        raise ConfigError(f"identity.mailmap: file not found: {mailmap}")
    return IdentityConfig(mailmap=mailmap)


def _inline_rule(entry: Any, index: int, default: bytes) -> Rule:
    section = f"scrub.rules[{index}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{section} must be a table")
    _check_keys(entry, section, {"id", "literal", "regex", "replacement"})
    rule_id = _value(entry, section, "id", str, required=True)
    assert rule_id is not None
    literal = _value(entry, section, "literal", str)
    regex = _value(entry, section, "regex", str)
    if (literal is None) == (regex is None):
        raise ConfigError(f"{section} needs exactly one of literal or regex")
    replacement = _value(entry, section, "replacement", str)
    chosen = default if replacement is None else replacement.encode()
    if literal is not None:
        return literal_rule(rule_id, literal.encode(), chosen)
    assert regex is not None
    return regex_rule(rule_id, regex.encode(), chosen)


def ensure_outside(path: Path, *roots: Path) -> None:
    for root in roots:
        if path.resolve().is_relative_to(root.resolve()):
            raise ConfigError(f"{path} must not be inside {root}")


def _check_locations(config: Config) -> None:
    source, output = config.source.repo, config.output.repo
    if output == source:
        raise ConfigError("output.repo must differ from source.repo")
    if output.is_relative_to(source):
        raise ConfigError(f"output.repo {output} must not be inside source.repo {source}")
    overrides = config.messages.overrides
    if overrides and (overrides.is_relative_to(source) or overrides.is_relative_to(output)):
        raise ConfigError(f"messages.overrides {overrides} must be outside both repositories")


def _qualified(section: str, key: str) -> str:
    return f"{section}.{key}" if section else key


def _check_keys(table: dict[str, Any], section: str, allowed: set[str]) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        names = ", ".join(_qualified(section, k) for k in unknown)
        raise ConfigError(f"unknown config key: {names}")


def _table(data: dict[str, Any], key: str, required: bool = False) -> dict[str, Any]:
    if key not in data:
        if required:
            raise ConfigError(f"missing [{key}] section")
        return {}
    value = data[key]
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be a table")
    return value


def _value[T](
    table: dict[str, Any], section: str, key: str, kind: type[T], required: bool = False
) -> T | None:
    if key not in table:
        if required:
            raise ConfigError(f"missing {_qualified(section, key)}")
        return None
    value = table[key]
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ConfigError(f"{_qualified(section, key)} must be of type {kind.__name__}")
    return value


def _strings(table: dict[str, Any], section: str, key: str) -> tuple[str, ...]:
    values = _value(table, section, key, list) or []
    if not all(isinstance(v, str) for v in values):
        raise ConfigError(f"{_qualified(section, key)} must be a list of strings")
    return tuple(values)


def _path(base: Path, value: str | None) -> Path:
    assert value is not None
    return (base / Path(value).expanduser()).resolve()
