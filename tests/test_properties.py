import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from revisionist import config as config_module
from revisionist import engine, report
from revisionist.fakerepo.builder import START, Person, RepoBuilder, When, digest
from revisionist.gitio import (
    EMPTY_BLOB,
    GITLINK_MODE,
    CatFile,
    all_objects,
    git,
    git_ok,
    parse_commit,
    tree_entries,
)
from revisionist.paths import PathMatcher, compile_patterns
from revisionist.timeplan import TimePlan

SECRET = b"S3CR3T-VALUE-42"
REPLACEMENT = b"***REMOVED***"
PATHS = ["a.txt", "TODO.md", "src/TODO.md", "src/app.py", "notes/x.md", "notes/sub/y.md", "copy"]
CONTENTS = [b"", b"alpha\n", b"beta\n", b"private plans\n", b"token=" + SECRET + b"\n"]
PATTERNS = ["TODO.md", "**/TODO.md", "notes", "notes/**/*.md", "*.txt", "src/*.py"]
OFFSETS = ["+0000", "+0100", "+0545", "-1200"]
PEOPLE = [Person("Ada Author", "ada@example.com"), Person("Old Name", "old@corp.example")]
MAILMAP = "New Name <new@example.com> <old@corp.example>\n"


@dataclass(frozen=True)
class TimeSpec:
    zone: str
    mode: str
    business_hours: tuple[str, str]
    active_hours: tuple[str, str]
    jitter: str
    seed: int
    offset: str


@dataclass(frozen=True)
class Scenario:
    ops: list[tuple]
    patterns: list[str]
    follow: bool
    scrub: bool
    clock: list[tuple[int, str, int]]
    time: TimeSpec | None
    mailmap: bool
    overrides: frozenset[int]


changes = st.dictionaries(
    st.sampled_from(PATHS), st.none() | st.sampled_from(CONTENTS), min_size=1, max_size=3
)
ops = st.lists(
    st.one_of(
        st.tuples(st.just("commit"), st.sampled_from(["main", "side"]), changes, st.booleans()),
        st.tuples(st.just("merge")),
        st.tuples(st.just("tag"), st.booleans()),
    ),
    max_size=8,
)
ticks = st.tuples(
    st.integers(-2 * 3600, 2 * 86400),
    st.sampled_from(OFFSETS),
    st.sampled_from([0, 0, -5 * 3600, 3600]),
)
times = st.none() | st.builds(
    TimeSpec,
    zone=st.sampled_from(["Europe/Paris", "Asia/Kathmandu", "America/New_York", "UTC"]),
    mode=st.sampled_from(["inside", "outside"]),
    business_hours=st.sampled_from([("09:00", "18:00"), ("10:00", "16:30")]),
    active_hours=st.sampled_from([("00:00", "24:00"), ("07:00", "23:30")]),
    jitter=st.sampled_from(["0s", "10m"]),
    seed=st.integers(0, 3),
    offset=st.sampled_from(["keep", "zone", "+0200"]),
)
scenarios = st.builds(
    Scenario,
    ops=ops,
    patterns=st.lists(st.sampled_from(PATTERNS), unique=True, max_size=3),
    follow=st.booleans(),
    scrub=st.booleans(),
    clock=st.lists(ticks, min_size=9, max_size=9),
    time=times,
    mailmap=st.booleans(),
    overrides=st.frozensets(st.integers(0, 7), max_size=3),
)


def message(index: int, leak: bool) -> bytes:
    return f"step {index}\n".encode() + (b"\nleaked " + SECRET + b"\n" if leak else b"")


def moments(scenario: Scenario) -> list[tuple[When, When | None]]:
    now, result = START, []
    for gap, offset, drift in scenario.clock:
        now += gap
        result.append(((now, offset), (now + drift, offset) if drift else None))
    return result


def build(repo: RepoBuilder, scenario: Scenario) -> dict[int, tuple[str, str]]:
    clock = moments(scenario)
    when, authored = clock[0]
    repo.commit(
        {"a.txt": b"alpha\n", "TODO.md": b"private plans\n"},
        message="root\n",
        when=when,
        author_when=authored,
    )
    created = {}
    for index, op in enumerate(scenario.ops):
        when, authored = clock[index + 1]
        person = PEOPLE[index % 2]
        match op:
            case ("commit", branch, files, leak):
                if repo.tip(branch) is None:
                    repo.create_branch(branch)
                parent = repo.tip(branch)
                assert parent
                oid = repo.commit(
                    files,
                    branch=branch,
                    message=message(index, leak),
                    when=when,
                    author_when=authored,
                    author=person,
                )
                created[index] = (oid, parent)
            case ("merge",):
                side, main = repo.tip("side"), repo.tip("main")
                assert main
                if side and not git_ok("merge-base", "--is-ancestor", side, main, cwd=repo.path):
                    oid = repo.merge(
                        "side", message=message(index, False), when=when, author=person
                    )
                    created[index] = (oid, main)
            case ("tag", leak):
                repo.tag(f"t{index}", message=message(index, leak), when=when, tagger=person)
    return created


def override(index: int, parent: str) -> str:
    return f"override {index}\n\nparent {parent}\nsecret {SECRET.decode()}\n"


def write_overrides(path: Path, scenario: Scenario, created: dict[int, tuple[str, str]]) -> None:
    entries = {
        created[i][0]: {"message": override(i, created[i][1])}
        for i in scenario.overrides
        if i in created
    }
    path.write_text(json.dumps(entries))


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Expectation:
    def __init__(self, repo: Path, scenario: Scenario) -> None:
        self.repo = repo
        self.scenario = scenario
        self.matcher: PathMatcher = compile_patterns(scenario.patterns)
        self.forbidden = self._forbidden()
        self._cat = CatFile(repo)
        self._scrubbed: dict[str, str] = {}

    def _forbidden(self) -> set[str]:
        if not self.scenario.follow:
            return set()
        trees = git("log", "--format=%T", "main", cwd=self.repo).decode().split()
        blobs = {
            oid
            for tree in set(trees)
            for mode, oid, path in tree_entries(self.repo, tree)
            if mode != GITLINK_MODE and self.matcher.matches(path)
        }
        blobs.discard(EMPTY_BLOB)
        return blobs

    def blob(self, oid: str) -> str:
        if not self.scenario.scrub:
            return oid
        if oid not in self._scrubbed:
            _, data = self._cat.read(oid)
            self._scrubbed[oid] = blob_id(data.replace(SECRET, REPLACEMENT))
        return self._scrubbed[oid]

    def tree(self, rev: str) -> dict[bytes, str]:
        return {
            path: self.blob(oid)
            for mode, oid, path in tree_entries(self.repo, rev)
            if not self.matcher.matches(path) and oid not in self.forbidden
        }

    def close(self) -> None:
        self._cat.close()


def time_table(spec: TimeSpec | None) -> str:
    if spec is None:
        return ""
    return (
        f'[time]\nzone = "{spec.zone}"\nmode = "{spec.mode}"\n'
        f"business_hours = {json.dumps(list(spec.business_hours))}\n"
        f"active_hours = {json.dumps(list(spec.active_hours))}\n"
        f'jitter = "{spec.jitter}"\nseed = {spec.seed}\noffset = "{spec.offset}"\n'
    )


def write_config(root: Path, source: Path, output: Path, scenario: Scenario):
    path = root / f"{output.name}.toml"
    scrub = f'[[scrub.rules]]\nid = "secret"\nliteral = "{SECRET.decode()}"\n'
    (root / "mailmap").write_text(MAILMAP)
    identity = f'[identity]\nmailmap = "{root / "mailmap"}"\n'
    path.write_text(
        f'[source]\nrepo = "{source}"\nbranch = "main"\n[output]\nrepo = "{output}"\n'
        f"[paths]\nexclude = {json.dumps(scenario.patterns)}\n"
        f"follow_content = {str(scenario.follow).lower()}\n"
        f'[messages]\noverrides = "{root / "messages.json"}"\n'
        + (scrub if scenario.scrub else "")
        + (identity if scenario.mailmap else "")
        + time_table(scenario.time)
    )
    return config_module.load(path)


def is_empty(repo: Path, rev: str) -> bool:
    if not git_ok("rev-parse", "--verify", "--quiet", f"{rev}^", cwd=repo):
        return False
    trees = git("rev-parse", f"{rev}^{{tree}}", f"{rev}^^{{tree}}", cwd=repo).split()
    return trees[0] == trees[1]


def assert_dates_applied(out: Path, commit_map: dict[str, str | None], dates: TimePlan) -> None:
    with CatFile(out) as cat:
        for old, new in commit_map.items():
            if new is None:
                continue
            raw = parse_commit(cat.read(new)[1])
            planned = dates.commits[old]
            assert (raw.author.timestamp, raw.author.offset) == (
                planned.author.timestamp,
                planned.author.offset,
            )
            assert (raw.committer.timestamp, raw.committer.offset) == (
                planned.committer.timestamp,
                planned.committer.offset,
            )


def assert_overrides_applied(
    out: Path, scenario: Scenario, created: dict[int, tuple[str, str]], result: engine.RewriteResult
) -> None:
    for index in scenario.overrides & created.keys():
        oid, parent = created[index]
        new = result.commit_map.get(oid)
        if new is None:
            continue
        expected = override(index, result.commit_map.get(parent) or parent).encode()
        if scenario.scrub:
            expected = expected.replace(SECRET, REPLACEMENT)
        assert git("cat-file", "commit", new, cwd=out).split(b"\n\n", 1)[1] == expected


def refs(repo: Path) -> str:
    return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()


@given(scenarios)
def test_rewrite_invariants(scenario: Scenario) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = RepoBuilder(root / "source")
        created = build(repo, scenario)
        before = digest(repo.path)
        config = write_config(root, repo.path, root / "out", scenario)
        write_overrides(root / "messages.json", scenario, created)

        try:
            result = engine.rewrite(config)
        except engine.EngineError as e:
            assert "would be pruned" in str(e)
            return

        out = config.output.repo
        assert digest(repo.path) == before
        expect = Expectation(repo.path, scenario)
        try:
            for old, new in result.commit_map.items():
                if new is not None:
                    assert {p: o for _, o, p in tree_entries(out, new)} == expect.tree(old)
        finally:
            expect.close()

        originals = {new: old for old, new in result.commit_map.items() if new}
        for commit in git("rev-list", "--no-merges", "HEAD", cwd=out).decode().split():
            assert is_empty(repo.path, originals[commit]) or not is_empty(out, commit)

        if scenario.scrub:
            assert [oid for oid, _, data in all_objects(out) if SECRET in data] == []
            shown = json.dumps(report.to_dict(result)) + report.summary(result)
            assert SECRET.decode() not in shown

        if result.dates is not None:
            assert_dates_applied(out, result.commit_map, result.dates)

        assert_overrides_applied(out, scenario, created, result)
        if scenario.mailmap:
            leftovers = [oid for oid, kind, data in all_objects(out) if b"old@corp.example" in data]
            assert leftovers == []

        again = write_config(root, out, root / "again", scenario)
        engine.rewrite(again)
        assert refs(again.output.repo) == refs(out)
