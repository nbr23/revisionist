import dataclasses
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from revisionist.fakerepo import manifest as manifest_module
from revisionist.fakerepo import oracle
from revisionist.fakerepo.generator import FakeRepoError, generate, validate
from revisionist.fakerepo.manifest import Manifest, Retired, Settings, TimePolicy
from revisionist.fakerepo.oracle import Problem

REVISIONIST = Path(sys.executable).with_name("revisionist")
FOLLOWED = ("copy", "rename")
PLACEHOLDERS = ("@SOURCE@", "@OUTPUT@", "@SECRETS@", "@HERE@")
REPLACEMENTS = ("***REMOVED***", "[redacted]", "XXXX", "<secret>")
ZONES = (
    "Europe/Paris",
    "America/New_York",
    "Asia/Kolkata",
    "Asia/Kathmandu",
    "Pacific/Apia",
    "Australia/Lord_Howe",
    "America/St_Johns",
    "UTC",
)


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
    replacement: str | None = None
    jitter: str | None = None
    time_seed: int | None = None
    offset: str | None = None


@dataclass(frozen=True)
class Outcome:
    seed: int
    settings: Settings
    workdir: Path
    template: Path | None
    problems: tuple[Problem, ...]

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def replay(self) -> str:
        return replay(self.seed, self.settings, self.template)

    def report(self) -> str:
        if self.ok:
            return f"seed {self.seed}: ok"
        lines = [f"seed {self.seed}: {len(self.problems)} problem(s)"]
        lines += [f"  {problem}" for problem in self.problems]
        lines += [f"  replay: {self.replay}", f"  work dir: {self.workdir}"]
        return "\n".join(lines)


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
    return DerivedConfig(
        exclude=tuple(exclude),
        rules=_rules(manifest, trufflehog),
        trufflehog=trufflehog,
        mailmap=manifest.identities,
        time=manifest.policy,
    )


def _rules(manifest: Manifest, trufflehog: bool) -> tuple[Rule, ...]:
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
    return tuple(rules)


def randomize(derived: DerivedConfig, manifest: Manifest, rng: random.Random) -> DerivedConfig:
    trufflehog = derived.trufflehog and rng.random() < 0.7
    rules = [
        replace(rule, replacement=rng.choice((None, *REPLACEMENTS))) if rule.literal else rule
        for rule in _rules(manifest, trufflehog)
    ]
    rng.shuffle(rules)
    exclude: list[str] = []
    for pattern in derived.exclude:
        spelling = rng.choice(_spellings(pattern, manifest))
        if spelling not in exclude:
            exclude.append(spelling)
    return replace(
        derived,
        exclude=tuple(exclude),
        rules=tuple(rules),
        trufflehog=trufflehog,
        replacement=rng.choice((None, *REPLACEMENTS)),
        jitter=rng.choice((None, "5m", "10m", "1h")),
        time_seed=rng.randint(0, 2**16),
        offset=rng.choice((None, "zone", "+0000", "-0330")),
    )


def _spellings(pattern: str, manifest: Manifest) -> list[str]:
    kept = manifest.expect.tip_paths
    options = [pattern]
    name = pattern.rsplit("/", 1)[-1].encode()
    if not any(path.rsplit(b"/", 1)[-1] == name for path in kept):
        options.append(f"**/{name.decode()}")
    parts = pattern.split("/")
    for depth in range(1, len(parts)):
        directory = "/".join(parts[:depth]).encode()
        if not any(path.startswith(directory + b"/") for path in kept):
            options.append(directory.decode())
    return options


def render(derived: DerivedConfig, here: Path) -> str:
    lines = [
        "[source]",
        'repo = "@SOURCE@"',
        'branch = "main"',
        "",
        "[output]",
        'repo = "@OUTPUT@"',
        "",
        "[paths]",
        f"exclude = {_array(derived.exclude)}",
        f"follow_content = {_bool(derived.follow_content)}",
        "",
        "[scrub]",
    ]
    if derived.replacement is not None:
        lines.append(f"replacement = {_literal(derived.replacement)}")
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
        lines += ["", "[messages]", 'overrides = "@SECRETS@/messages.json"']
    if derived.mailmap:
        here.mkdir(parents=True, exist_ok=True)
        (here / "mailmap").write_bytes(
            b"".join(
                b"%s <%s> <%s>\n" % (e.canonical.name, e.canonical.email, e.old.email)
                for e in derived.mailmap
            )
        )
        lines += ["", "[identity]", 'mailmap = "@HERE@/mailmap"']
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
        if derived.jitter is not None:
            lines.append(f"jitter = {_basic(derived.jitter)}")
        if derived.time_seed is not None:
            lines.append(f"seed = {derived.time_seed}")
        if derived.offset is not None:
            lines.append(f"offset = {_basic(derived.offset)}")
    return "\n".join(lines) + "\n"


def instantiate(template: str, *, source: Path, output: Path, secrets: Path, here: Path) -> Path:
    secrets.mkdir(parents=True, exist_ok=True)
    text = template
    for placeholder, value in zip(PLACEHOLDERS, (source, output, secrets, here), strict=True):
        text = text.replace(placeholder, str(value))
    path = secrets / "revisionist.toml"
    path.write_text(text)
    return path


def write(derived: DerivedConfig, *, source: Path, output: Path, secrets: Path) -> Path:
    template = render(derived, secrets)
    return instantiate(template, source=source, output=output, secrets=secrets, here=secrets)


def revisionist(
    *args: str | Path, manifest: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = None
    if manifest is not None:
        editor = [sys.executable, "-m", "revisionist.fakerepo.editor", "--manifest"]
        env = {**os.environ, "GIT_EDITOR": shlex.join([*editor, str(manifest)])}
    return subprocess.run([REVISIONIST, *map(str, args)], capture_output=True, env=env, check=False)


def random_settings(seed: int) -> Settings:
    rng = random.Random(seed)
    while True:
        settings = Settings(
            commits=rng.randint(24, 90),
            branches=rng.randint(0, 5),
            tags=rng.randint(0, 5),
            secret_density=round(rng.uniform(0.05, 0.4), 2),
            violation_ratio=round(rng.uniform(0, 0.7), 2),
            binaries=rng.randint(0, 3),
            odd_names=rng.random() < 0.7,
            identities=rng.randint(0, 4),
            zone=rng.choice(ZONES),
            mode=rng.choice(("outside", "inside")),
            business_hours=rng.choice((("09:00", "18:00"), ("08:30", "17:30"), ("10:00", "19:00"))),
            active_hours=rng.choice((("07:00", "23:30"), ("00:00", "24:00"), ("06:00", "22:00"))),
            start=rng.choice(("2024-03-18", "2023-10-20", "2021-03-01", "2011-12-15")),
            days=rng.randint(20, 300),
        )
        try:
            validate(settings)
        except FakeRepoError:
            continue
        return settings


def replay(seed: int, settings: Settings, template: Path | None = None) -> str:
    words = ["revisionist-explore", "run", "--seed", str(seed)]
    defaults = Settings()
    for field in dataclasses.fields(Settings):
        value = getattr(settings, field.name)
        if value != getattr(defaults, field.name):
            words += ["--set", f"{field.name}={_setting(value)}"]
    if template is not None:
        words += ["--config", str(template)]
    return shlex.join(words)


def _setting(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, tuple):
        return "-".join(value)
    return str(value)


def run(seed: int, settings: Settings, workdir: Path, template: Path | None = None) -> Outcome:
    workdir.mkdir(parents=True, exist_ok=True)
    source, output = workdir / "source", workdir / "output"
    manifest_path = workdir / "manifest.json"
    manifest = generate(seed, settings, source)
    manifest_module.dump(manifest, manifest_path)
    if template is None:
        derived = randomize(derive(manifest), manifest, random.Random(seed))
        text, here = render(derived, workdir), workdir
    else:
        text, here = template.read_text(), template.resolve().parent
    secrets = workdir / "secrets"
    config = instantiate(text, source=source, output=output, secrets=secrets, here=here)
    reviewed = _has_overrides(config)
    steps = [
        ("plan", ["plan", "--config", config, "--report", secrets / "plan.json"]),
        *([("review", ["review", "--config", config])] if reviewed else []),
        ("rewrite", ["rewrite", "--config", config, "--report", secrets / "rewrite.json"]),
        ("verify", ["verify", "--config", config]),
    ]
    problems: list[Problem] = []
    for name, args in steps:
        proc = revisionist(*args, manifest=manifest_path if name == "review" else None)
        if proc.returncode != 0:
            problems.append(
                Problem("revisionist", f"{name} exited with {proc.returncode}: {_tail(proc)}")
            )
            break
    else:
        problems += oracle.check(output, manifest, reviewed=reviewed)
        problems += _reruns(text, workdir, output, secrets / "messages.json", here)
    return Outcome(seed, settings, workdir, template, tuple(problems))


def _reruns(text: str, workdir: Path, output: Path, overrides: Path, here: Path) -> list[Problem]:
    problems = []
    for name, source, label in (
        ("again", workdir / "source", "a second rewrite"),
        ("twice", output, "rewriting the output"),
    ):
        secrets = workdir / f"{name}-secrets"
        secrets.mkdir()
        if overrides.exists():
            shutil.copy(overrides, secrets / "messages.json")
        config = instantiate(text, source=source, output=workdir / name, secrets=secrets, here=here)
        proc = revisionist("rewrite", "--config", config)
        if proc.returncode != 0:
            problems.append(
                Problem("rerun", f"{label} exited with {proc.returncode}: {_tail(proc)}")
            )
        elif not oracle.same_refs(output, workdir / name):
            problems.append(Problem("rerun", f"{label} gives different refs"))
    return problems


def _has_overrides(config: Path) -> bool:
    data = tomllib.loads(config.read_text())
    return "overrides" in data.get("messages", {})


def _tail(proc: subprocess.CompletedProcess[bytes]) -> str:
    lines = (proc.stderr or proc.stdout).decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else "no output"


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
