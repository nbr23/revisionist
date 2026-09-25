import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from revisionist.errors import RevisionistError
from revisionist.gitio import git_editor
from revisionist.history import Commit, History
from revisionist.paths import DroppedPath
from revisionist.scrub import RuleSet

HEADER = "@@@ commit "
INFO = "@@@"
ERROR = "# error: "
SHA = re.compile(r"[0-9a-f]{40}")
ESCAPED = re.compile(r"\\*@@@")
PREAMBLE = (
    "# revisionist review\n"
    '# Edit the messages below, then save and quit. "@@@" lines are information.\n'
    "# Delete a whole block to leave that commit for later.\n"
)

type Overrides = dict[str, str | None]


class ReviewError(RevisionistError):
    pass


@dataclass(frozen=True)
class Flag:
    oid: str
    dropped: tuple[DroppedPath, ...]
    scrubbed: tuple[bytes, ...]
    mentions: tuple[bytes, ...]
    reviewed: bool


@dataclass(frozen=True)
class Entry:
    oid: str
    info: tuple[str, ...]
    message: str


def flag(
    history: History,
    commit_map: Mapping[str, str | None],
    dropped: Mapping[str, Sequence[DroppedPath]],
    scrubbed: Mapping[str, Sequence[bytes]],
    overrides: Mapping[str, str | None],
) -> tuple[Flag, ...]:
    matcher = _mentions(dropped)
    flags = []
    for commit in history.commits:
        if not commit_map.get(commit.oid):
            continue
        found = {m.group() for m in matcher.finditer(commit.message)} if matcher else set()
        lost = tuple(dropped.get(commit.oid, ()))
        cleaned = tuple(scrubbed.get(commit.oid, ()))
        if lost or cleaned or found:
            flags.append(
                Flag(commit.oid, lost, cleaned, tuple(sorted(found)), commit.oid in overrides)
            )
    return tuple(sorted(flags, key=lambda f: not f.mentions))


def _mentions(dropped: Mapping[str, Sequence[DroppedPath]]) -> re.Pattern[bytes] | None:
    names = {entry.path for entries in dropped.values() for entry in entries}
    names |= {path.rsplit(b"/", 1)[-1] for path in names}
    if not names:
        return None
    alternation = b"|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(rb"(?<![A-Za-z0-9_.-])(?:" + alternation + rb")(?![A-Za-z0-9_-])")


def normalize(text: str) -> str:
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def render(entries: Sequence[Entry]) -> str:
    parts = [PREAMBLE]
    for entry in entries:
        parts.append(f"\n{HEADER}{entry.oid}\n")
        parts.extend(f"{INFO} {line}\n" for line in entry.info)
        body = normalize(entry.message).split("\n")[:-1]
        parts.extend(("\\" + line if ESCAPED.match(line) else line) + "\n" for line in body)
    return "".join(parts)


def parse(text: str, offered: Collection[str]) -> dict[str, str]:
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    info = False
    for number, line in enumerate(text.split("\n"), start=1):
        if line.startswith(HEADER):
            oid = line[len(HEADER) :].strip()
            if not SHA.fullmatch(oid):
                raise ReviewError(f"line {number}: expected '{HEADER}<sha>'")
            if oid not in offered:
                raise ReviewError(f"line {number}: commit {oid} was not offered for review")
            if oid in blocks:
                raise ReviewError(f"line {number}: commit {oid} appears twice")
            current = blocks[oid] = []
            info = True
        elif current is not None and not (info and line.startswith(INFO)):
            info = False
            current.append(line[1:] if line.startswith("\\") and ESCAPED.match(line) else line)
    messages = {}
    for oid, lines in blocks.items():
        messages[oid] = normalize("\n".join(lines))
        if not messages[oid]:
            raise ReviewError(f"commit {oid}: the message is empty")
    return messages


def load(path: Path | None) -> Overrides:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ReviewError(f"{path}: {e}") from None
    if not isinstance(data, dict):
        raise ReviewError(f"{path}: expected an object keyed by commit SHA")
    overrides: Overrides = {}
    for oid, entry in data.items():
        message = entry.get("message") if isinstance(entry, dict) else None
        valid = isinstance(entry, dict) and set(entry) == {"message"}
        if not (SHA.fullmatch(oid) and valid and (message is None or isinstance(message, str))):
            raise ReviewError(f'{path}: entry {oid!r} must be {{"message": <text or null>}}')
        overrides[oid] = message
    return overrides


def save(path: Path, overrides: Mapping[str, str | None]) -> None:
    data = {oid: {"message": overrides[oid]} for oid in sorted(overrides)}
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def edit(
    path: Path,
    history: History,
    flags: Sequence[Flag],
    rules: RuleSet | None,
    include_reviewed: bool = False,
) -> str:
    if not path.parent.is_dir():
        raise ReviewError(f"directory of {path} does not exist")
    overrides = load(path)
    chosen = [f for f in flags if include_reviewed or not f.reviewed]
    if not chosen:
        return "Nothing to review"
    commits = {c.oid: c for c in history.commits}
    originals = {f.oid: shown(commits[f.oid], rules) for f in chosen}
    entries = [
        Entry(f.oid, _info(f, rules), _current(overrides.get(f.oid), originals[f.oid]))
        for f in chosen
    ]
    edited = _run_editor(render(entries), path.parent, originals.keys())
    for oid, message in edited.items():
        overrides[oid] = None if message == originals[oid] else message
    save(path, overrides)
    changed = sum(1 for oid in edited if overrides[oid] is not None)
    later = len(chosen) - len(edited)
    return f"Reviewed {len(edited)} commit(s), {changed} message(s) changed, {later} left for later"


def shown(commit: Commit, rules: RuleSet | None) -> str:
    try:
        text = commit.message.decode(commit.encoding.decode() if commit.encoding else "utf-8")
    except (LookupError, UnicodeDecodeError):
        text = commit.message.decode("utf-8", "replace")
    if rules:
        text = rules.scrub(text.encode())[0].decode("utf-8", "replace")
    return normalize(text)


def _current(override: str | None, original: str) -> str:
    return original if override is None else normalize(override)


def _info(flag: Flag, rules: RuleSet | None) -> tuple[str, ...]:
    def show(path: bytes) -> str:
        text = (rules.scrub(path)[0] if rules else path).decode("utf-8", "backslashreplace")
        return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)

    lines = []
    if flag.dropped:
        lines.append("dropped: " + ", ".join(f"{show(e.path)} ({e.reason})" for e in flag.dropped))
    if flag.scrubbed:
        lines.append("scrubbed: " + ", ".join(show(path) for path in flag.scrubbed))
    if flag.mentions:
        lines.append("mentions: " + ", ".join(show(path) for path in flag.mentions))
    return tuple(lines)


def _run_editor(text: str, cwd: Path, offered: Collection[str]) -> dict[str, str]:
    editor = git_editor(cwd)
    if not editor:
        raise ReviewError("no editor configured; set GIT_EDITOR, core.editor, VISUAL or EDITOR")
    with tempfile.TemporaryDirectory(prefix="revisionist-review-") as tmp:
        file = Path(tmp) / "review.txt"
        while True:
            file.write_bytes(text.encode("utf-8"))
            command = ["sh", "-c", f'{editor} "$@"', editor, str(file)]
            if subprocess.run(command, cwd=cwd, check=False).returncode != 0:
                raise ReviewError("the editor exited with an error; nothing was saved")
            data = file.read_bytes()
            try:
                return parse(data.decode("utf-8"), offered)
            except (ReviewError, UnicodeDecodeError) as e:
                print(f"revisionist: {e}", file=sys.stderr)
                lines = data.decode("utf-8", "replace").splitlines(keepends=True)
                while lines and lines[0].startswith(ERROR):
                    lines.pop(0)
                text = f"{ERROR}{e}\n" + "".join(lines)
