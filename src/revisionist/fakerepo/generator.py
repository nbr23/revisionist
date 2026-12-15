import random
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from revisionist import policy as policy_module
from revisionist.errors import RevisionistError
from revisionist.fakerepo.builder import Content, File, Person, RepoBuilder, Symlink
from revisionist.fakerepo.credentials import fake_credentials
from revisionist.fakerepo.env import isolated_git
from revisionist.fakerepo.manifest import (
    VERSION,
    CleanBlob,
    Dropped,
    Expect,
    Identity,
    Location,
    Manifest,
    Mention,
    Reference,
    Retired,
    Secret,
    Settings,
    Structure,
    TagInfo,
    TimePolicy,
    Violation,
)
from revisionist.gitio import (
    EMPTY_BLOB,
    CatFile,
    GitError,
    RawCommit,
    git,
    parse_commit,
    parse_tag,
    tree_entries,
)

PRESETS = {"golden": (1885, Settings(commits=80, secret_density=0.3))}
BRANCH = "main"
BUSINESS_DAYS = ("mon", "tue", "wed", "thu", "fri")
ZONES = ("Europe/Paris", "America/New_York", "Asia/Kolkata", "Asia/Kathmandu")
FIRST = ("Alex", "Sam", "Robin", "Kim", "Jordan", "Noor", "Priya", "Tenzin", "Maya", "Luis")
LAST = ("Martin", "Okafor", "Silva", "Nakamura", "Sharma", "Gurung", "Keller", "Novak", "Reyes")
COMPANIES = ("acme", "globex", "initech", "umbrella", "hooli", "vandelay", "wonka", "stark")
FEATURES = (
    "search",
    "billing",
    "export",
    "auth",
    "cache",
    "reports",
    "onboarding",
    "webhooks",
    "audit",
    "metrics",
    "sync",
    "upload",
)
CODENAMES = ("NIGHTJAR", "BASILISK", "TAMARIND", "OUBLIETTE", "PERIHELION", "MARZIPAN")
HOSTS = ("ci", "jenkins", "vault", "build", "deploy", "grafana")
WORDS = (
    "retry",
    "queue",
    "window",
    "parser",
    "token",
    "bucket",
    "shard",
    "lease",
    "ledger",
    "cursor",
    "batch",
    "signal",
    "filter",
    "record",
    "handler",
    "session",
    "anchor",
    "stream",
    "worker",
    "schema",
)
VERBS = ("Add", "Fix", "Refactor", "Update", "Tune", "Document", "Simplify", "Handle", "Rework")
NOUNS = (
    "retry logic",
    "config loader",
    "cache eviction",
    "logging",
    "the parser",
    "CLI flags",
    "timeouts",
    "error messages",
    "metrics",
    "pagination",
)
MENTIONABLE = (b"TODO.md", b"CLAUDE.md", b"AGENTS.md", b"ideas.md", b"roadmap.md")
MENTIONS = (
    "Update {name} with the new plan",
    "See {name} for context",
    "Follow the conventions in {name}",
    "Move the open items out of {name}",
)
PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
REGEXES = {
    "db-password": (r"(?i)(db_password\s*=\s*)\S+", r"\1***REMOVED***"),
    "ticket": (r"\bSEC-\d{4}\b", "SEC-XXXX"),
}
KINDS = {
    "github": "github",
    "aws": "aws",
    "internal-host": "literal",
    "codename": "literal",
    "db-password": "regex",
    "ticket": "regex",
}
FAMILIES = tuple(KINDS)
CREDENTIAL_FAMILIES = ("github", "aws")
MIN_BRANCH_SHARE = 0.35
DAY = 86400
NOTES_ONLY = 0.15
MIXED = 0.2
MAIN_FILES = (
    b"README.md",
    b"docs/guide.md",
    b"src/app.py",
    b"src/util.py",
    b"config/settings.toml",
    b"docs/notes.md",
    b"src/todo.py",
    b"scripts/deploy.sh",
)
REFERENCE_LINES = {
    "full": b"This reverts commit %s.\n",
    "short": b"Fixes a regression from %s.\n",
    "pruned": b"Follows up on %s.\n",
    "reviewed": b"See %s for the first attempt.\n",
    "tag": b"Includes %s.\n",
}
ABBREVIATIONS = (7, 8, 10, 12)
ODD_NAMES = (
    b"docs/caf\xe9.txt",
    b"docs/with space.md",
    b'docs/quote"d.txt',
    b"docs/new\nline.txt",
    "docs/résumé.md".encode(),
)


class FakeRepoError(RevisionistError):
    pass


@dataclass(frozen=True)
class Op:
    kind: str
    lane: str
    others: tuple[str, ...] = ()


@dataclass
class Persona:
    canonical: Person
    zone: str
    retired: tuple[Person, ...] = ()
    switch: int = 0
    uses: int = 0

    def identity(self, ts: int) -> Person:
        if not self.retired or ts >= self.switch:
            return self.canonical
        self.uses += 1
        return self.retired[self.uses % len(self.retired)]


@dataclass
class Plant:
    family: str
    target: str


@dataclass
class Draft:
    files: dict[bytes, Content | None] = field(default_factory=dict)
    body: list[bytes] = field(default_factory=list)
    flavour: str | None = None
    mention: bytes | None = None
    locations: list[tuple[str, int, Location]] = field(default_factory=list)

    def kept(self, dropped: dict[bytes, tuple[str, bytes | None]]) -> bool:
        return any(path not in dropped for path in self.files)


@dataclass
class Pool:
    values: tuple[tuple[bytes, ...], ...]
    locations: list[list[Location]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.locations = [[] for _ in self.values]


def generate(seed: int, settings: Settings, out: Path) -> Manifest:
    validate(settings)
    if out.exists() and any(out.iterdir()):
        raise FakeRepoError(f"{out} must not exist or must be empty")
    with isolated_git():
        return _Generator(seed, settings, out).run()


def validate(settings: Settings) -> None:
    for name in ("commits", "branches", "tags", "binaries", "identities", "days"):
        value = getattr(settings, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise FakeRepoError(f"{name} must be a non-negative integer")
    for name in ("secret_density", "violation_ratio"):
        value = getattr(settings, name)
        if not 0 <= value <= 1:
            raise FakeRepoError(f"{name} must be between 0 and 1")
    if settings.branches > len(FEATURES):
        raise FakeRepoError(f"branches must be at most {len(FEATURES)}")
    if settings.days < 1:
        raise FakeRepoError("days must be at least 1")
    try:
        date.fromisoformat(settings.start)
    except ValueError:
        raise FakeRepoError(f"start {settings.start!r} is not an ISO date") from None
    try:
        _policy(settings)
    except policy_module.PolicyError as e:
        raise FakeRepoError(str(e)) from None
    work, branch_total = _shape(settings)
    needed = max(len(_specials(settings)), settings.tags) + 1
    if work - branch_total < needed:
        raise FakeRepoError(
            f"commits={settings.commits} leaves {max(work - branch_total, 0)} main-line commits;"
            f" these settings need at least {needed}"
        )


def _policy(settings: Settings) -> policy_module.Policy:
    return policy_module.build(
        zone=settings.zone,
        mode=settings.mode,
        business_days=BUSINESS_DAYS,
        business_hours=settings.business_hours,
        active_hours=settings.active_hours,
    )


def _shape(settings: Settings) -> tuple[int, int]:
    octopus = settings.branches >= 3
    work = settings.commits - (settings.branches - (1 if octopus else 0))
    if not settings.branches:
        return work, 0
    return work, max(settings.branches, int(work * MIN_BRANCH_SHARE))


def _specials(settings: Settings) -> list[str]:
    intros = ["todo", "agents", "notes", "internal", "nested"]
    rest = ["copy", "rename", "mention", "mention", "mention"]
    if settings.secret_density > 0:
        rest.append("secret-path")
    if settings.odd_names:
        rest += ["odd-names", "latin1"]
    rest += ["binary"] * max(settings.binaries - 1, 0)
    return intros + rest


def _offset(zone: str, ts: int) -> str:
    local = datetime.fromtimestamp(ts, policy_module.load_zone(zone))
    delta = local.utcoffset()
    assert delta is not None
    minutes = int(delta.total_seconds()) // 60
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}"


class _Generator:
    def __init__(self, seed: int, settings: Settings, out: Path) -> None:
        self.seed = seed
        self.settings = settings
        self.rng = random.Random(seed)
        # A separate stream, so planting references leaves every decision of the main one unchanged.
        self.references_rng = random.Random(f"{seed}/references")
        self.policy = _policy(settings)
        self.repo = RepoBuilder(out, branch=BRANCH)
        self.path = self.repo.path
        self.company, self.oldcorp = self.rng.sample(COMPANIES, 2)
        self.codename = self.rng.choice(CODENAMES)
        self.dropped: dict[bytes, tuple[str, bytes | None]] = {}
        self.modifiable: list[bytes] = []
        self.pending: dict[str, list[bytes]] = {}
        self.taggable: list[str] = []
        self.mentions: list[Mention] = []
        self.encoded: list[str] = []
        self.merges: list[str] = []
        self.octopus: list[str] = []
        self.rebased: list[str] = []
        self.binaries: list[bytes] = []
        self.odd: list[bytes] = []
        self.decoys = [b"src/todo.py", b"docs/notes.md"]
        self.tag_info: list[TagInfo] = []
        self.dst_days: list[int] = []
        self.personas: list[Persona] = []
        self.env_files = 0
        self.numbers: dict[str, int] = {}
        self.kept: dict[str, bool] = {}
        self.due: list[tuple[int, str]] = []
        self.intents: list[tuple[str, str, str, bytes]] = []
        self.pools = self._pools()

    def run(self) -> Manifest:
        ops = self._schedule()
        commit_ops = [i for i, op in enumerate(ops) if op.kind != "fork"]
        stamps = self._instants(len(commit_ops))
        committed = dict(zip(commit_ops, stamps, strict=True))
        authored = dict(committed)
        self.personas = self._personas(stamps)
        rebased_ops = self._rebase(ops, committed)
        specials = self._assign_specials(ops)
        plants = self._assign_plants(ops)
        self.due = self._assign_references(ops)
        owners = {op.lane: self.rng.choice(self.personas) for op in ops if op.kind == "fork"}
        for index, op in enumerate(ops):
            if op.kind == "fork":
                self.repo.create_branch(op.lane, self.repo.tip(BRANCH))
            elif op.kind == "merge":
                self._merge(op, committed[index])
            else:
                persona = owners.get(op.lane) or self.rng.choice(self.personas)
                if author_gap := self._author_gap(index, rebased_ops):
                    authored[index] = committed[index] - author_gap
                oid = self._commit(
                    index,
                    op,
                    persona,
                    committed[index],
                    authored[index],
                    specials.get(index),
                    plants.get(index, []),
                    rebased=index in rebased_ops,
                )
                if index in rebased_ops:
                    self.rebased.append(oid)
        self._tags()
        return self._collect()

    def _schedule(self) -> list[Op]:
        settings = self.settings
        lanes = [f"feature/{slug}" for slug in self.rng.sample(FEATURES, settings.branches)]
        octopus = len(lanes) >= 3
        work, branch_total = _shape(settings)
        counts = [1] * len(lanes)
        for _ in range(branch_total - len(lanes)):
            counts[self.rng.randrange(len(lanes))] += 1
        streams: dict[str, list[Op]] = {BRANCH: [Op("commit", BRANCH)] * (work - branch_total - 1)}
        for i, lane in enumerate(lanes):
            stream = [Op("fork", lane)] + [Op("commit", lane)] * counts[i]
            if octopus and i == len(lanes) - 2:
                stream.append(Op("merge", BRANCH, (lane, lanes[-1])))
            elif not (octopus and i == len(lanes) - 1):
                stream.append(Op("merge", BRANCH, (lane,)))
            streams[lane] = stream
        ops = [Op("root", BRANCH)]
        while any(streams.values()):
            ready = [
                name
                for name, stream in streams.items()
                if stream
                and not (
                    stream[0].kind == "merge" and any(streams[o] for o in stream[0].others[1:])
                )
            ]
            ops.append(streams[self.rng.choice(ready)].pop(0))
        return ops

    def _instants(self, count: int) -> list[int]:
        start = date.fromisoformat(self.settings.start)
        days = [self.rng.randrange(self.settings.days) for _ in range(count)]
        self.dst_days = self._dst_days(start)
        for offset in self.dst_days:
            days[self.rng.randrange(count)] = offset
        stamps = sorted(self._instant(start + timedelta(days=offset)) for offset in sorted(days))
        for i in range(1, len(stamps)):
            stamps[i] = max(stamps[i], stamps[i - 1] + 1)
        return stamps

    def _dst_days(self, start: date) -> list[int]:
        return [
            d
            for d in range(self.settings.days)
            if 0 < self._length(start + timedelta(days=d)) != DAY
        ]

    def _midnight(self, day: date) -> int:
        return int(datetime.combine(day, time(), self.policy.tz).timestamp())

    def _length(self, day: date) -> int:
        return self._midnight(day + timedelta(days=1)) - self._midnight(day)

    def _instant(self, day: date) -> int:
        if self._length(day) <= 0:
            return self._instant(day + timedelta(days=1))
        low = self._midnight(day)
        high = low + self._length(day)
        violate = self.rng.random() < self.settings.violation_ratio
        candidate = low
        for _ in range(200):
            candidate = self.rng.randrange(low, high)
            if self.policy.is_allowed(candidate) != violate:
                break
        return candidate

    def _personas(self, stamps: list[int]) -> list[Persona]:
        count = max(4, self.settings.identities + 1)
        firsts = self.rng.sample(FIRST, min(count, len(FIRST)))
        personas = []
        for i in range(count):
            first = firsts[i % len(firsts)]
            last = self.rng.choice(LAST)
            suffix = "" if i < len(firsts) else str(i)
            handle = f"{first.lower()}.{last.lower()}{suffix}"
            canonical = Person(f"{first} {last}", f"{handle}@{self.company}.example")
            persona = Persona(canonical, ZONES[i % len(ZONES)])
            if i < self.settings.identities:
                persona.retired = self._retired(i, first, last, handle)
                span = stamps[-1] - stamps[0]
                persona.switch = stamps[0] + int(span * self.rng.uniform(0.3, 0.7))
            personas.append(persona)
        return personas

    def _retired(self, index: int, first: str, last: str, handle: str) -> tuple[Person, ...]:
        match index % 3:
            case 0:
                return (Person(f"{first} {last}", f"{handle}@{self.oldcorp}.example"),)
            case 1:
                nick = f"{first.lower()}{self.rng.randint(10, 99)}"
                return (Person(nick, f"{nick}@mail.example"),)
            case _:
                return (
                    Person(f"{first} {last}".upper(), f"{first}.{last}@Legacy.Example"),
                    Person(f"{first} {last}".lower(), f"{handle}@legacy.example"),
                )

    def _rebase(self, ops: list[Op], committed: dict[int, int]) -> set[int]:
        lanes = [op.lane for op in ops if op.kind == "fork"]
        if not lanes:
            return set()
        indices = [i for i, op in enumerate(ops) if op.kind == "commit" and op.lane == lanes[0]]
        if len(indices) < 2:
            return set()
        for i in indices:
            committed[i] = committed[indices[-1]]
        return set(indices)

    def _author_gap(self, index: int, rebased: set[int]) -> int:
        if index in rebased or self.rng.random() >= 0.15:
            return 0
        return self.rng.randint(600, 3 * 86400)

    def _assign_specials(self, ops: list[Op]) -> dict[int, str]:
        main = [i for i, op in enumerate(ops) if op.kind == "commit" and op.lane == BRANCH]
        specials = _specials(self.settings)
        intros, rest = specials[:5], specials[5:]
        self.rng.shuffle(rest)
        positions = sorted(self.rng.sample(main, len(specials)))
        return dict(zip(positions, intros + rest, strict=True))

    def _assign_plants(self, ops: list[Op]) -> dict[int, list[Plant]]:
        density = self.settings.secret_density
        commits = [i for i, op in enumerate(ops) if op.kind in ("commit", "root")]
        if not density:
            return {}
        count = max(len(FAMILIES), round(density * len(commits)))
        families = list(FAMILIES) + [
            self.rng.choice(FAMILIES) for _ in range(count - len(FAMILIES))
        ]
        plants: dict[int, list[Plant]] = {}
        for family in families:
            roll = self.rng.random()
            target = "file" if roll < 0.6 else "message" if roll < 0.9 else "dropped"
            plants.setdefault(self.rng.choice(commits), []).append(Plant(family, target))
        return plants

    def _assign_references(self, ops: list[Op]) -> list[tuple[int, str]]:
        main = [i for i, op in enumerate(ops) if op.kind == "commit" and op.lane == BRANCH]
        middle = main[len(main) // 3 : 2 * len(main) // 3]
        due = [(0, "reviewed")]
        if middle:
            due += sorted(
                (self.references_rng.choice(middle), kind) for kind in ("full", "short", "pruned")
            )
        return due

    def _pools(self) -> dict[str, Pool]:
        creds = [fake_credentials(self.rng.getrandbits(32)) for _ in range(2)]
        hosts = self.rng.sample(HOSTS, 2)
        alnum = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        return {
            "github": Pool(tuple((c.github.encode(),) for c in creds)),
            "aws": Pool(tuple((c.aws_id.encode(), c.aws_secret.encode()) for c in creds)),
            "internal-host": Pool(
                tuple(
                    (f"{h}-{self.rng.randint(1, 9)}.{self.company}-internal.example".encode(),)
                    for h in hosts
                )
            ),
            "codename": Pool(((self.codename.encode(),),)),
            "db-password": Pool(
                tuple(
                    ("".join(self.rng.choice(alnum) for _ in range(16)).encode(),) for _ in range(3)
                )
            ),
            "ticket": Pool(
                tuple((f"SEC-{self.rng.randint(1000, 9999)}".encode(),) for _ in range(4))
            ),
        }

    def _secret_line(self, family: str, values: tuple[bytes, ...]) -> bytes:
        match family:
            case "github":
                return b"GITHUB_TOKEN=%s\n" % values
            case "aws":
                return b"aws_access_key_id = %s\naws_secret_access_key = %s\n" % values
            case "internal-host":
                return b"ci_url = https://%s/build\n" % values
            case "codename":
                return b"Part of project %s.\n" % values
            case "db-password":
                return b"db_password = %s\n" % values
            case _:
                return b"# %s: %s\n" % (values[0], self._sentence())

    def _sentence(self) -> bytes:
        words = [self.rng.choice(WORDS) for _ in range(self.rng.randint(4, 9))]
        return (" ".join(words).capitalize() + ".").encode()

    def _line(self, path: bytes) -> bytes:
        a, b = self.rng.choice(WORDS), self.rng.choice(WORDS)
        n = self.rng.randint(1, 999)
        if path.endswith(b".py"):
            return f"def {a}_{b}():\n    return {n}\n\n".encode()
        if path.endswith(b".toml"):
            return f"{a}_{b} = {n}\n".encode()
        if path.endswith(b".sh"):
            return f"echo {a} {b}\n".encode()
        return b"- " + self._sentence() + b"\n"

    def _subject(self) -> str:
        subject = f"{self.rng.choice(VERBS)} {self.rng.choice(NOUNS)}"
        if self.rng.random() < 0.3:
            subject += f" in {self.rng.choice(WORDS)} handling"
        return subject

    def _read(self, lane: str, path: bytes) -> bytes | None:
        tip = self.repo.tip(lane)
        if tip is None:
            return None
        try:
            return git("cat-file", "blob", tip.encode() + b":" + path, cwd=self.path)
        except GitError:
            return None

    def _append(self, lane: str, draft: Draft, path: bytes, text: bytes) -> None:
        current = draft.files.get(path)
        if not isinstance(current, bytes):
            current = self._read(lane, path) or b""
        draft.files[path] = current + text

    def _drop(
        self,
        draft: Draft,
        path: bytes,
        content: bytes | File,
        category: str,
        origin: bytes | None = None,
        modifiable: bool = True,
    ) -> None:
        draft.files[path] = content
        self.dropped.setdefault(path, (category, origin))
        if modifiable:
            self.modifiable.append(path)

    def _root(self, draft: Draft) -> None:
        project = self.rng.choice(FEATURES).capitalize()
        draft.files.update(
            {
                b"README.md": f"# {project} service\n\n".encode() + self._sentence() + b"\n",
                b"src/app.py": b"def main():\n    return 0\n\n",
                b"src/util.py": b"def identity(value):\n    return value\n\n",
                b"src/.gitkeep": b"",
                b"src/todo.py": b"class TodoList:\n    items = []\n\n",
                b"config/settings.toml": b"[service]\nport = 8080\n",
                b"docs/guide.md": b"# Guide\n\n" + self._sentence() + b"\n",
                b"docs/notes.md": b"# Release notes\n\n" + self._sentence() + b"\n",
                b"docs/latest": Symlink(b"guide.md"),
                b"scripts/deploy.sh": File(b"#!/bin/sh\nset -e\n", "100755"),
            }
        )
        self._drop(draft, b"CLAUDE.md", self._doc(b"Agent instructions"), "agent-notes")

    def _doc(self, title: bytes) -> bytes:
        return b"# " + title + b"\n\n" + self._sentence() + b"\n"

    def _special(self, name: str, draft: Draft) -> None:
        match name:
            case "todo":
                self._drop(draft, b"TODO.md", self._doc(b"TODO"), "todo")
            case "agents":
                self._drop(draft, b"AGENTS.md", self._doc(b"Agents"), "agent-notes")
                self._drop(draft, b".cursor/rules/style.mdc", self._doc(b"Style"), "agent-notes")
            case "notes":
                meeting = f"notes/meeting-{self.rng.randint(1, 28):02d}.md".encode()
                self._drop(draft, b"notes/ideas.md", self._doc(b"Ideas"), "notes")
                self._drop(draft, meeting, self._doc(b"Meeting"), "notes")
                self._drop(draft, b"notes/.gitkeep", b"", "notes", modifiable=False)
                if self.settings.odd_names:
                    self._drop(draft, b"notes/r\xe9union.md", self._doc(b"R\xe9union"), "notes")
                    self.odd.append(b"notes/r\xe9union.md")
                if self.settings.binaries:
                    data = PNG + self.rng.randbytes(32) + self.codename.encode() + b"\0"
                    self._drop(draft, b"notes/diagram.png", File(data), "notes", modifiable=False)
                    self.binaries.append(b"notes/diagram.png")
            case "internal":
                self._drop(draft, b"docs/internal/roadmap.md", self._doc(b"Roadmap"), "internal")
            case "nested":
                self._drop(draft, b"src/CLAUDE.md", self._doc(b"Module notes"), "agent-notes")
            case "copy":
                content = self._read(BRANCH, b"TODO.md") or b""
                self._drop(draft, b"docs/plan.md", content, "copy", b"TODO.md", modifiable=False)
            case "rename":
                content = self._read(BRANCH, b"notes/ideas.md") or b""
                draft.files[b"notes/ideas.md"] = None
                self.modifiable.remove(b"notes/ideas.md")
                self._drop(
                    draft, b"ideas.md", content, "rename", b"notes/ideas.md", modifiable=False
                )
            case "secret-path":
                (host,) = self.pools["internal-host"].values[0]
                path = b"notes/" + host + b".md"
                self._drop(draft, path, self._doc(b"Build farm"), "notes", modifiable=False)
                draft.locations.append(("internal-host", 0, Location("path", path=path)))
            case "odd-names":
                for path in ODD_NAMES:
                    draft.files[path] = path + b"\n" + self._sentence() + b"\n"
                    self.odd.append(path)
            case "binary":
                path = f"assets/{self.rng.choice(WORDS)}-{len(self.binaries)}.png".encode()
                draft.files[path] = File(PNG + self.rng.randbytes(48))
                self.binaries.append(path)
            case "latin1":
                draft.flavour = "latin1"
            case "mention":
                names = {path.rsplit(b"/", 1)[-1] for path in self.dropped}
                draft.flavour = "mention"
                draft.mention = self.rng.choice([n for n in MENTIONABLE if n in names])

    def _plant(self, plant: Plant, op: Op, draft: Draft) -> None:
        pool = self.pools[plant.family]
        index = self.rng.randrange(len(pool.values))
        line = self._secret_line(plant.family, pool.values[index])
        target = plant.target
        if target == "dropped" and not (op.lane == BRANCH and self.modifiable):
            target = "file"
        if target == "message":
            draft.body.append(line)
            location = Location("commit")
        else:
            if target == "dropped":
                path = self.rng.choice(self.modifiable)
            else:
                path = self._secret_file(plant.family, op.lane)
            self._append(op.lane, draft, path, line)
            location = Location("blob", path=path)
        draft.locations.append((plant.family, index, location))

    def _secret_file(self, family: str, lane: str) -> bytes:
        if family in CREDENTIAL_FAMILIES:
            self.env_files += 1
            path = f"config/local-{self.env_files}.env".encode()
            if self.rng.random() < 0.5:
                self.pending.setdefault(lane, []).append(path)
            return path
        if family == "internal-host":
            return self.rng.choice([b"config/settings.toml", b"scripts/deploy.sh"])
        if family == "codename":
            return self.rng.choice([b"README.md", b"docs/guide.md"])
        if family == "db-password":
            return b"config/settings.toml"
        return self._lane_file(lane)

    def _lane_file(self, lane: str) -> bytes:
        if lane == BRANCH:
            return b"src/app.py"
        return f"src/{lane.removeprefix('feature/')}.py".encode()

    def _work(self, op: Op, draft: Draft) -> None:
        if op.lane == BRANCH:
            for path in self.rng.sample(MAIN_FILES, self.rng.randint(1, 3)):
                self._append(op.lane, draft, path, self._line(path))
            return
        path = self._lane_file(op.lane)
        self._append(op.lane, draft, path, self._line(path))
        if self.rng.random() < 0.2:
            self._append(op.lane, draft, b"src/util.py", self._line(b"src/util.py"))

    def _changes(self, op: Op, special: str | None, draft: Draft) -> None:
        if op.kind == "root":
            self._root(draft)
            return
        for path in self.pending.pop(op.lane, []):
            draft.files[path] = None
        if special:
            self._special(special, draft)
            if draft.flavour or self.rng.random() < 0.5:
                self._work(op, draft)
            return
        roll = self.rng.random() if op.lane == BRANCH and self.modifiable else 1.0
        if roll >= NOTES_ONLY:
            self._work(op, draft)
        if roll < NOTES_ONLY + MIXED:
            path = self.rng.choice(self.modifiable)
            self._append(op.lane, draft, path, self._line(path))

    def _commit(
        self,
        position: int,
        op: Op,
        persona: Persona,
        committed: int,
        authored: int,
        special: str | None,
        plants: list[Plant],
        rebased: bool,
    ) -> str:
        draft = Draft()
        self._changes(op, special, draft)
        for plant in plants:
            self._plant(plant, op, draft)
        reference = self._reference(position, op, draft)
        number = None if op.kind == "root" else len(self.numbers) + 1
        committer = self.personas[0] if rebased else persona
        oid = self.repo.commit(
            draft.files,
            message=self._message(op, draft, number),
            branch=op.lane,
            when=(committed, _offset(committer.zone, committed)),
            author_when=(authored, _offset(persona.zone, authored)),
            author=persona.identity(authored),
            committer=committer.identity(committed),
            encoding="ISO-8859-1" if draft.flavour == "latin1" else None,
        )
        for family, index, location in draft.locations:
            self.pools[family].locations[index].append(replace(location, commit=oid))
        if number is not None:
            self.numbers[oid] = number
        self.kept[oid] = draft.kept(self.dropped)
        if reference:
            self.intents.append(("commit", oid, *reference))
        if draft.flavour == "latin1":
            self.encoded.append(oid)
        if draft.mention:
            self.mentions.append(Mention(oid, draft.mention))
        if op.lane == BRANCH and draft.kept(self.dropped):
            self.taggable.append(oid)
        return oid

    def _reference(self, index: int, op: Op, draft: Draft) -> tuple[str, bytes] | None:
        if op.kind != "commit" or op.lane != BRANCH or not draft.kept(self.dropped):
            return None
        kinds = [
            kind
            for start, kind in self.due
            if start <= index and (kind == "reviewed") == bool(draft.mention)
        ]
        for kind in kinds:
            # TruffleHog can mistake a nearby full SHA for a legacy GitHub token.
            if kind in ("full", "pruned") and any(
                family == "github" and loc.object == "commit" for family, _, loc in draft.locations
            ):
                continue
            if not (targets := self._targets(kind, self.repo.tip(BRANCH))):
                continue
            self.due = [entry for entry in self.due if entry[1] != kind]
            target = self.references_rng.choice(targets)
            text = target.encode()[: self._abbreviation(kind)]
            draft.body.append(REFERENCE_LINES[kind] % text)
            return target, text
        return None

    def _targets(self, kind: str, tip: str | None) -> list[str]:
        if tip is None:
            return []
        ancestors = git("rev-list", tip, cwd=self.path).decode().split()
        kept = kind != "pruned"
        found = [oid for oid in ancestors if oid in self.numbers and self.kept[oid] == kept]
        if kind != "short":
            return found
        first = set(git("rev-list", "--first-parent", tip, cwd=self.path).decode().split())
        return [oid for oid in found if oid not in first] or found

    def _abbreviation(self, kind: str) -> int:
        if kind == "full":
            return 40
        if kind == "pruned":
            return self.references_rng.choice((*ABBREVIATIONS, 40))
        return self.references_rng.choice(ABBREVIATIONS)

    def _message(self, op: Op, draft: Draft, number: int | None) -> bytes:
        if op.kind == "root":
            subject = b"Initial commit"
        elif draft.mention:
            subject = self.rng.choice(MENTIONS).format(name=draft.mention.decode()).encode()
        else:
            subject = self._subject().encode()
        if draft.flavour == "latin1":
            subject = "Café: ".encode("latin-1") + subject
        if number is not None:
            subject += b" (#%d)" % number
        lines = list(draft.body)
        if self.rng.random() < 0.3:
            lines.append(self._sentence() + b"\n")
        return subject + (b"\n\n" + b"".join(lines) if lines else b"\n")

    def _merge(self, op: Op, committed: int) -> None:
        maintainer = self.personas[0]
        names = [f"'{lane}'" for lane in op.others]
        if len(names) == 1:
            message = f"Merge branch {names[0]}\n"
        else:
            message = f"Merge branches {', '.join(names[:-1])} and {names[-1]}\n"
        oid = self.repo.merge(
            *op.others,
            message=message,
            branch=BRANCH,
            when=(committed, _offset(maintainer.zone, committed)),
            author=maintainer.identity(committed),
        )
        self.merges.append(oid)
        if len(op.others) > 1:
            self.octopus.append(oid)

    def _tags(self) -> None:
        count = min(self.settings.tags, len(self.taggable))
        targets = [
            self.taggable[i] for i in sorted(self.rng.sample(range(len(self.taggable)), count))
        ]
        annotated = list(range(0, count, 2))
        visible = self._visible_families()
        planted: set[int] = set()
        if visible and annotated:
            density = self.settings.secret_density
            planted = {i for i in annotated if self.rng.random() < density * 2} or {annotated[-1]}
        referring = [i for i in annotated if self._targets("tag", targets[i])]
        referred = self.references_rng.choice(referring) if referring else None
        maintainer = self.personas[0]
        for i, target in enumerate(targets):
            name = f"v0.{i + 1}.0"
            self.tag_info.append(TagInfo(name, i in annotated, target))
            if i not in annotated:
                self.repo.tag(name, target)
                continue
            parent = parse_commit(git("cat-file", "commit", target, cwd=self.path)).committer
            ts = parent.timestamp + self.rng.randint(600, 2 * 86400)
            message = f"Release {name}\n\n- ".encode() + self._sentence() + b"\n"
            if self.settings.odd_names and i == 0:
                message += b"Caf\xe9 edition\n"
            if i in planted:
                family = self.rng.choice(visible)
                pool = self.pools[family]
                choices = [
                    k for k, locs in enumerate(pool.locations) if self._visible(family, locs)
                ]
                index = self.rng.choice(choices)
                message += self._secret_line(family, pool.values[index])
                pool.locations[index].append(Location("tag", commit=target, tag=name))
            if i == referred:
                oid = self.references_rng.choice(self._targets("tag", target))
                text = oid.encode()[: self._abbreviation("tag")]
                message += REFERENCE_LINES["tag"] % text
                self.intents.append(("tag", name, oid, text))
            self.repo.tag(
                name,
                target,
                message=message,
                when=(ts, _offset(maintainer.zone, ts)),
                tagger=maintainer.identity(ts),
            )

    def _visible(self, family: str, locations: list[Location]) -> bool:
        if family not in CREDENTIAL_FAMILIES:
            return True
        return any(location.object in ("blob", "commit") for location in locations)

    def _visible_families(self) -> list[str]:
        return [
            family
            for family, pool in self.pools.items()
            if any(self._visible(family, locations) for locations in pool.locations)
        ]

    def _collect(self) -> Manifest:
        tip = self.repo.tip()
        assert tip
        order = git("rev-list", "--topo-order", "--reverse", BRANCH, cwd=self.path).split()
        commits: dict[str, RawCommit] = {}
        trees: dict[str, dict[bytes, str]] = {}
        with CatFile(self.path) as cat:
            for raw_oid in order:
                oid = raw_oid.decode()
                commits[oid] = parse_commit(cat.read(oid)[1])
                trees[oid] = {path: blob for _, blob, path in tree_entries(self.path, oid)}
            tags = {
                info.name: parse_tag(
                    cat.read(
                        git("rev-parse", f"refs/tags/{info.name}", cwd=self.path).decode().strip()
                    )[1]
                )
                for info in self.tag_info
                if info.annotated
            }
        dropped = self._dropped_entries(commits, trees)
        self._check_content_follow(trees, dropped)
        secrets = self._secret_entries()
        values = [v for s in secrets for v in s.values]
        cap = max(
            [c.author.timestamp for c in commits.values()]
            + [c.committer.timestamp for c in commits.values()]
            + [t.tagger.timestamp for t in tags.values() if t.tagger]
        )
        dropped_paths = {d.path for d in dropped}
        tip_paths = sorted(p for p in trees[tip] if p not in dropped_paths)
        clean = []
        with CatFile(self.path) as cat:
            for path in tip_paths:
                data = cat.read(trees[tip][path])[1]
                if not any(v in data for v in values):
                    clean.append(CleanBlob(path, trees[tip][path]))
        return Manifest(
            version=VERSION,
            seed=self.seed,
            settings=self.settings,
            branch=BRANCH,
            source_tip=tip,
            policy=TimePolicy(
                self.settings.zone,
                self.settings.mode,
                BUSINESS_DAYS,
                self.settings.business_hours,
                self.settings.active_hours,
            ),
            cap=cap,
            secrets=tuple(secrets),
            dropped=tuple(dropped),
            identities=self._identity_entries(commits, tags),
            violations=self._violations(commits, tags),
            mentions=tuple(self.mentions),
            references=self._reference_entries(commits, trees, tags, dropped_paths),
            structure=Structure(
                merges=tuple(self.merges),
                octopus=tuple(self.octopus),
                rebased=tuple(self.rebased),
                tags=tuple(self.tag_info),
                binaries=tuple(self.binaries),
                odd_names=tuple(self.odd),
                encoded_messages=tuple(self.encoded),
                decoys=tuple(self.decoys),
                dst_days=tuple(
                    (date.fromisoformat(self.settings.start) + timedelta(days=d)).isoformat()
                    for d in self.dst_days
                ),
            ),
            expect=Expect(
                tip_paths=tuple(tip_paths),
                clean_blobs=tuple(clean),
                tags=tuple(sorted(info.name for info in self.tag_info)),
            ),
        )

    def _dropped_entries(
        self, commits: dict[str, RawCommit], trees: dict[str, dict[bytes, str]]
    ) -> list[Dropped]:
        entries = []
        for path in sorted(self.dropped):
            category, origin = self.dropped[path]
            blobs: set[str] = set()
            changed = []
            for oid, raw in commits.items():
                blob = trees[oid].get(path)
                if blob is None:
                    continue
                before = trees[raw.parents[0]].get(path) if raw.parents else None
                if blob != before:
                    changed.append(oid)
                if blob != EMPTY_BLOB:
                    blobs.add(blob)
            if changed:
                entries.append(
                    Dropped(path, category, tuple(sorted(blobs)), tuple(changed), origin)
                )
        return entries

    def _check_content_follow(
        self, trees: dict[str, dict[bytes, str]], dropped: list[Dropped]
    ) -> None:
        paths = {d.path for d in dropped}
        blobs = {blob for d in dropped for blob in d.blobs}
        for oid, tree in trees.items():
            for path, blob in tree.items():
                if path not in paths and blob in blobs:
                    raise FakeRepoError(
                        f"generator bug: kept path {path!r} in {oid} holds a dropped blob"
                    )

    def _reference_entries(
        self,
        commits: dict[str, RawCommit],
        trees: dict[str, dict[bytes, str]],
        tags: dict,
        dropped_paths: set[bytes],
    ) -> tuple[Reference, ...]:
        def pruned(oid: str) -> bool:
            raw = commits[oid]
            if len(raw.parents) != 1:
                return False
            before, after = trees[raw.parents[0]], trees[oid]
            changed = {
                path for path in before.keys() | after.keys() if before.get(path) != after.get(path)
            }
            return bool(changed) and changed <= dropped_paths

        entries = []
        for kind, source, target, text in self.intents:
            if kind == "commit":
                if pruned(source):
                    raise FakeRepoError(f"generator bug: referring commit {source} is pruned")
                message, number = commits[source].message, self.numbers[source]
            else:
                message, number = tags[source].message, None
            if not re.search(rb"\b" + text + rb"\b", message):
                raise FakeRepoError(f"generator bug: {kind} {source} does not hold its reference")
            entries.append(
                Reference(
                    kind, source, number, target, self.numbers[target], text, not pruned(target)
                )
            )
        return tuple(entries)

    def _secret_entries(self) -> list[Secret]:
        entries = []
        for family in FAMILIES:
            pool = self.pools[family]
            pattern, replacement = REGEXES.get(family, (None, None))
            for k, (values, locations) in enumerate(zip(pool.values, pool.locations, strict=True)):
                if locations:
                    entries.append(
                        Secret(
                            f"{family}-{k + 1}",
                            KINDS[family],
                            family,
                            values,
                            tuple(locations),
                            pattern,
                            replacement,
                        )
                    )
        return entries

    def _identity_entries(self, commits: dict[str, RawCommit], tags: dict) -> tuple[Retired, ...]:
        idents = [(c.author.name, c.author.email) for c in commits.values()]
        idents += [(c.committer.name, c.committer.email) for c in commits.values()]
        idents += [(t.tagger.name, t.tagger.email) for t in tags.values() if t.tagger]
        entries = []
        for persona in self.personas:
            canonical = Identity(persona.canonical.name.encode(), persona.canonical.email.encode())
            for old in persona.retired:
                key = (old.name.encode(), old.email.encode())
                count = idents.count(key)
                if count:
                    entries.append(Retired(Identity(*key), canonical, count))
        return tuple(entries)

    def _violations(self, commits: dict[str, RawCommit], tags: dict) -> tuple[Violation, ...]:
        found = []
        for oid, raw in commits.items():
            for role, ident in (("author", raw.author), ("committer", raw.committer)):
                if not self.policy.is_allowed(ident.timestamp):
                    date_text = f"{ident.timestamp} {ident.offset.decode()}"
                    found.append(Violation("commit", oid, role, date_text))
        for name, tag in tags.items():
            if tag.tagger and not self.policy.is_allowed(tag.tagger.timestamp):
                date_text = f"{tag.tagger.timestamp} {tag.tagger.offset.decode()}"
                found.append(Violation("tag", name, "tagger", date_text))
        return tuple(found)
