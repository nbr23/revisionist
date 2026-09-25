import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from revisionist.errors import RevisionistError
from revisionist.paths import PathMatcher, PatternError, compile_patterns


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
class Config:
    path: Path
    source: SourceConfig
    output: OutputConfig
    paths: PathsConfig = field(default_factory=PathsConfig)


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
    _check_keys(data, "", {"source", "output", "paths"})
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
