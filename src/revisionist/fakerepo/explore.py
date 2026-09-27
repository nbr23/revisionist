import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from revisionist.fakerepo.manifest import Manifest, Retired, TimePolicy

REVISIONIST = Path(sys.executable).with_name("revisionist")
FOLLOWED = ("copy", "rename")


@dataclass(frozen=True)
class Rule:
    id: str
    literal: str | None = None
    regex: str | None = None
    replacement: str | None = None


@dataclass(frozen=True)
class DerivedConfig:
    exclude: tuple[str, ...]
    rules: tuple[Rule, ...]
    trufflehog: bool
    mailmap: tuple[Retired, ...]
    time: TimePolicy | None
    follow_content: bool = True
    overrides: bool = True


def derive(manifest: Manifest, *, trufflehog: bool | None = None) -> DerivedConfig:
    if trufflehog is None:
        trufflehog = shutil.which("trufflehog") is not None
    exclude: list[str] = []
    for entry in manifest.dropped:
        if entry.category in FOLLOWED:
            continue
        try:
            pattern = entry.path.decode()
        except UnicodeDecodeError:
            pattern = entry.path.rsplit(b"/", 1)[0].decode()
        if pattern not in exclude:
            exclude.append(pattern)
    rules: list[Rule] = []
    families: set[str] = set()
    for secret in manifest.secrets:
        if secret.kind == "regex":
            if secret.family not in families:
                families.add(secret.family)
                rules.append(
                    Rule(secret.family, regex=secret.pattern, replacement=secret.replacement)
                )
        elif secret.kind == "literal" or not trufflehog:
            for k, value in enumerate(secret.values, start=1):
                rule_id = secret.id if len(secret.values) == 1 else f"{secret.id}-{k}"
                rules.append(Rule(rule_id, literal=value.decode()))
    return DerivedConfig(
        exclude=tuple(exclude),
        rules=tuple(rules),
        trufflehog=trufflehog,
        mailmap=manifest.identities,
        time=manifest.policy,
    )


def write(derived: DerivedConfig, *, source: Path, output: Path, secrets: Path) -> Path:
    secrets.mkdir(parents=True, exist_ok=True)
    lines = [
        "[source]",
        f"repo = {_basic(str(source))}",
        'branch = "main"',
        "",
        "[output]",
        f"repo = {_basic(str(output))}",
        "",
        "[paths]",
        f"exclude = {_array(derived.exclude)}",
        f"follow_content = {_bool(derived.follow_content)}",
        "",
        "[scrub]",
    ]
    for rule in derived.rules:
        lines += ["", "[[scrub.rules]]", f"id = {_basic(rule.id)}"]
        if rule.literal is not None:
            lines.append(f"literal = {_literal(rule.literal)}")
        if rule.regex is not None:
            lines.append(f"regex = {_literal(rule.regex)}")
        if rule.replacement is not None:
            lines.append(f"replacement = {_literal(rule.replacement)}")
    if derived.trufflehog:
        lines += ["", "[trufflehog]", "run = true"]
    if derived.overrides:
        lines += ["", "[messages]", f"overrides = {_basic(str(secrets / 'messages.json'))}"]
    if derived.mailmap:
        mailmap = secrets / "mailmap"
        mailmap.write_bytes(
            b"".join(
                b"%s <%s> <%s>\n" % (e.canonical.name, e.canonical.email, e.old.email)
                for e in derived.mailmap
            )
        )
        lines += ["", "[identity]", f"mailmap = {_basic(str(mailmap))}"]
    if derived.time:
        t = derived.time
        lines += [
            "",
            "[time]",
            f"zone = {_basic(t.zone)}",
            f"mode = {_basic(t.mode)}",
            f"business_days = {_array(t.business_days)}",
            f"business_hours = {_array(t.business_hours)}",
            f"active_hours = {_array(t.active_hours)}",
        ]
    path = secrets / "revisionist.toml"
    path.write_text("\n".join(lines) + "\n")
    return path


def revisionist(*args: str | Path, manifest: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    env = None
    if manifest is not None:
        editor = [sys.executable, "-m", "revisionist.fakerepo.editor", "--manifest"]
        env = {**os.environ, "GIT_EDITOR": shlex.join([*editor, str(manifest)])}
    return subprocess.run([REVISIONIST, *map(str, args)], capture_output=True, env=env, check=False)


def _basic(text: str) -> str:
    return json.dumps(text)


def _literal(text: str) -> str:
    if "'" in text or "\n" in text:
        raise ValueError(f"cannot write {text!r} as a TOML literal string")
    return f"'{text}'"


def _array(items: tuple[str, ...]) -> str:
    return "[" + ", ".join(_basic(item) for item in items) + "]"


def _bool(value: bool) -> str:
    return "true" if value else "false"
