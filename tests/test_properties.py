import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from builder import RepoBuilder, digest
from hypothesis import given
from hypothesis import strategies as st

from revisionist import config as config_module
from revisionist import engine
from revisionist.gitio import (
    EMPTY_BLOB,
    GITLINK_MODE,
    CatFile,
    all_objects,
    git,
    git_ok,
    tree_entries,
)
from revisionist.paths import PathMatcher, compile_patterns

SECRET = b"S3CR3T-VALUE-42"
REPLACEMENT = b"***REMOVED***"
PATHS = ["a.txt", "TODO.md", "src/TODO.md", "src/app.py", "notes/x.md", "notes/sub/y.md", "copy"]
CONTENTS = [b"", b"alpha\n", b"beta\n", b"private plans\n", b"token=" + SECRET + b"\n"]
PATTERNS = ["TODO.md", "**/TODO.md", "notes", "notes/**/*.md", "*.txt", "src/*.py"]


@dataclass(frozen=True)
class Scenario:
    ops: list[tuple]
    patterns: list[str]
    follow: bool
    scrub: bool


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
scenarios = st.builds(
    Scenario,
    ops=ops,
    patterns=st.lists(st.sampled_from(PATTERNS), unique=True, max_size=3),
    follow=st.booleans(),
    scrub=st.booleans(),
)


def message(index: int, leak: bool) -> bytes:
    return f"step {index}\n".encode() + (b"\nleaked " + SECRET + b"\n" if leak else b"")


def build(repo: RepoBuilder, scenario: Scenario) -> None:
    repo.commit({"a.txt": b"alpha\n", "TODO.md": b"private plans\n"}, message="root\n")
    for index, op in enumerate(scenario.ops):
        match op:
            case ("commit", branch, files, leak):
                if repo.tip(branch) is None:
                    repo.create_branch(branch)
                repo.commit(files, branch=branch, message=message(index, leak))
            case ("merge",):
                side, main = repo.tip("side"), repo.tip("main")
                assert main
                if side and not git_ok("merge-base", "--is-ancestor", side, main, cwd=repo.path):
                    repo.merge("side", message=message(index, False))
            case ("tag", leak):
                repo.tag(f"t{index}", message=message(index, leak))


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


def write_config(root: Path, source: Path, output: Path, scenario: Scenario):
    path = root / f"{output.name}.toml"
    scrub = f'[[scrub.rules]]\nid = "secret"\nliteral = "{SECRET.decode()}"\n'
    path.write_text(
        f'[source]\nrepo = "{source}"\nbranch = "main"\n[output]\nrepo = "{output}"\n'
        f"[paths]\nexclude = {json.dumps(scenario.patterns)}\n"
        f"follow_content = {str(scenario.follow).lower()}\n" + (scrub if scenario.scrub else "")
    )
    return config_module.load(path)


def is_empty(repo: Path, rev: str) -> bool:
    if not git_ok("rev-parse", "--verify", "--quiet", f"{rev}^", cwd=repo):
        return False
    trees = git("rev-parse", f"{rev}^{{tree}}", f"{rev}^^{{tree}}", cwd=repo).split()
    return trees[0] == trees[1]


def refs(repo: Path) -> str:
    return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()


@given(scenarios)
def test_rewrite_invariants(scenario: Scenario) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = RepoBuilder(root / "source")
        build(repo, scenario)
        before = digest(repo.path)
        config = write_config(root, repo.path, root / "out", scenario)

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

        again = write_config(root, out, root / "again", scenario)
        engine.rewrite(again)
        assert refs(again.output.repo) == refs(out)
