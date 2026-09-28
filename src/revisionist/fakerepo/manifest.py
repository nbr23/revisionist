import dataclasses
import json
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

VERSION = 2


@dataclass(frozen=True)
class Settings:
    commits: int = 60
    branches: int = 4
    tags: int = 4
    secret_density: float = 0.15
    violation_ratio: float = 0.3
    binaries: int = 3
    odd_names: bool = True
    identities: int = 3
    zone: str = "Europe/Paris"
    mode: str = "outside"
    business_hours: tuple[str, str] = ("09:00", "18:00")
    active_hours: tuple[str, str] = ("07:00", "23:30")
    start: str = "2024-03-18"
    days: int = 240


@dataclass(frozen=True)
class TimePolicy:
    zone: str
    mode: str
    business_days: tuple[str, ...]
    business_hours: tuple[str, str]
    active_hours: tuple[str, str]


@dataclass(frozen=True)
class Location:
    object: str
    commit: str | None = None
    path: bytes | None = None
    tag: str | None = None


@dataclass(frozen=True)
class Secret:
    id: str
    kind: str
    family: str
    values: tuple[bytes, ...]
    locations: tuple[Location, ...]
    pattern: str | None = None
    replacement: str | None = None


@dataclass(frozen=True)
class Dropped:
    path: bytes
    category: str
    blobs: tuple[str, ...]
    commits: tuple[str, ...]
    origin: bytes | None = None


@dataclass(frozen=True)
class Identity:
    name: bytes
    email: bytes


@dataclass(frozen=True)
class Retired:
    old: Identity
    canonical: Identity
    count: int


@dataclass(frozen=True)
class Violation:
    object: str
    id: str
    role: str
    date: str


@dataclass(frozen=True)
class Mention:
    commit: str
    name: bytes


@dataclass(frozen=True)
class Reference:
    object: str
    source: str
    number: int | None
    target: str
    target_number: int
    text: bytes
    kept: bool


@dataclass(frozen=True)
class TagInfo:
    name: str
    annotated: bool
    target: str


@dataclass(frozen=True)
class Structure:
    merges: tuple[str, ...]
    octopus: tuple[str, ...]
    rebased: tuple[str, ...]
    tags: tuple[TagInfo, ...]
    binaries: tuple[bytes, ...]
    odd_names: tuple[bytes, ...]
    encoded_messages: tuple[str, ...]
    decoys: tuple[bytes, ...]
    dst_days: tuple[str, ...]


@dataclass(frozen=True)
class CleanBlob:
    path: bytes
    blob: str


@dataclass(frozen=True)
class Expect:
    tip_paths: tuple[bytes, ...]
    clean_blobs: tuple[CleanBlob, ...]
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Manifest:
    version: int
    seed: int
    settings: Settings
    branch: str
    source_tip: str
    policy: TimePolicy
    cap: int
    secrets: tuple[Secret, ...]
    dropped: tuple[Dropped, ...]
    identities: tuple[Retired, ...]
    violations: tuple[Violation, ...]
    mentions: tuple[Mention, ...]
    references: tuple[Reference, ...]
    structure: Structure
    expect: Expect

    @property
    def dropped_paths(self) -> frozenset[bytes]:
        return frozenset(d.path for d in self.dropped)

    @property
    def dropped_blobs(self) -> frozenset[str]:
        return frozenset(blob for d in self.dropped for blob in d.blobs)


class ManifestError(ValueError):
    pass


def dumps(manifest: Manifest) -> str:
    return json.dumps(_encode(manifest), indent=2) + "\n"


def dump(manifest: Manifest, path: Path) -> None:
    path.write_text(dumps(manifest))


def loads(text: str) -> Manifest:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise ManifestError(f"expected a version {VERSION} manifest")
    return _decode(Manifest, data)


def load(path: Path) -> Manifest:
    return loads(path.read_text())


# Git data is bytes; surrogateescape keeps non-UTF-8 bytes lossless through JSON's \udcXX escapes
# while ASCII stays readable.
def _encode(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _encode(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, bytes):
        return value.decode("utf-8", "surrogateescape")
    if isinstance(value, tuple | list):
        return [_encode(item) for item in value]
    return value


def _decode(kind: Any, value: Any) -> Any:
    origin = get_origin(kind)
    if origin in (Union, types.UnionType):
        options = get_args(kind)
        if value is None and type(None) in options:
            return None
        (inner,) = [option for option in options if option is not type(None)]
        return _decode(inner, value)
    if origin is tuple:
        args = get_args(kind)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_decode(args[0], item) for item in value)
        return tuple(_decode(arg, item) for arg, item in zip(args, value, strict=True))
    if dataclasses.is_dataclass(kind):
        hints = get_type_hints(kind)
        return kind(**{name: _decode(hints[name], item) for name, item in value.items()})
    if kind is bytes:
        return value.encode("utf-8", "surrogateescape")
    if kind is float and isinstance(value, int):
        return float(value)
    if not isinstance(value, kind):
        raise ManifestError(f"expected {kind.__name__}, got {type(value).__name__}")
    return value
