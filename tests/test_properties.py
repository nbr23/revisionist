import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from builder import RepoBuilder, digest
from hypothesis import given
from hypothesis import strategies as st

from revisionist import config as config_module
from revisionist import engine
from revisionist.gitio import EMPTY_BLOB, GITLINK_MODE, git, git_ok, tree_entries
from revisionist.paths import compile_patterns

PATHS = ["a.txt", "TODO.md", "src/TODO.md", "src/app.py", "notes/x.md", "notes/sub/y.md", "copy"]
CONTENTS = [b"", b"alpha\n", b"beta\n", b"private plans\n"]
PATTERNS = ["TODO.md", "**/TODO.md", "notes", "notes/**/*.md", "*.txt", "src/*.py"]


@dataclass(frozen=True)
class Scenario:
    ops: list[tuple]
    patterns: list[str]
    follow: bool


changes = st.dictionaries(
    st.sampled_from(PATHS), st.none() | st.sampled_from(CONTENTS), min_size=1, max_size=3
)
ops = st.lists(
    st.one_of(
        st.tuples(st.just("commit"), st.sampled_from(["main", "side"]), changes),
        st.tuples(st.just("merge")),
        st.tuples(st.just("tag")),
    ),
    max_size=8,
)
scenarios = st.builds(
    Scenario,
    ops=ops,
    patterns=st.lists(st.sampled_from(PATTERNS), unique=True, max_size=3),
    follow=st.booleans(),
)


def build(repo: RepoBuilder, scenario: Scenario) -> None:
    repo.commit({"a.txt": b"alpha\n", "TODO.md": b"private plans\n"}, message="root\n")
    for index, op in enumerate(scenario.ops):
        match op:
            case ("commit", branch, files):
                if repo.tip(branch) is None:
                    repo.create_branch(branch)
                repo.commit(files, branch=branch, message=f"commit {index}\n")
            case ("merge",):
                side, main = repo.tip("side"), repo.tip("main")
                assert main
                if side and not git_ok("merge-base", "--is-ancestor", side, main, cwd=repo.path):
                    repo.merge("side", message=f"merge {index}\n")
            case ("tag",):
                repo.tag(f"t{index}", message=f"tag {index}\n")


def filtered_tree(repo: Path, rev: str, matcher, forbidden: set[str]) -> dict[bytes, str]:
    return {
        path: oid
        for mode, oid, path in tree_entries(repo, rev)
        if not matcher.matches(path) and (mode == GITLINK_MODE or oid not in forbidden)
    }


def forbidden_blobs(repo: Path, matcher, follow: bool) -> set[str]:
    if not follow:
        return set()
    trees = git("log", "--format=%T", "main", cwd=repo).decode().split()
    blobs = {
        oid
        for tree in set(trees)
        for mode, oid, path in tree_entries(repo, tree)
        if mode != GITLINK_MODE and matcher.matches(path)
    }
    blobs.discard(EMPTY_BLOB)
    return blobs


def write_config(
    root: Path, source: Path, output: Path, scenario: Scenario
) -> config_module.Config:
    path = root / f"{output.name}.toml"
    path.write_text(
        f'[source]\nrepo = "{source}"\nbranch = "main"\n[output]\nrepo = "{output}"\n'
        f"[paths]\nexclude = {json.dumps(scenario.patterns)}\n"
        f"follow_content = {str(scenario.follow).lower()}\n"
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
def test_exclusion_invariants(scenario: Scenario) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = RepoBuilder(root / "source")
        build(repo, scenario)
        before = digest(repo.path)
        matcher = compile_patterns(scenario.patterns)
        forbidden = forbidden_blobs(repo.path, matcher, scenario.follow)
        config = write_config(root, repo.path, root / "out", scenario)

        try:
            result = engine.rewrite(config)
        except engine.EngineError as e:
            assert "would be pruned" in str(e)
            return

        out = config.output.repo
        assert digest(repo.path) == before
        for old, new in result.commit_map.items():
            if new is None:
                continue
            expected = filtered_tree(repo.path, old, matcher, forbidden)
            assert filtered_tree(out, new, matcher, set()) == expected
            assert {p: o for _, o, p in tree_entries(out, new)} == expected

        originals = {new: old for old, new in result.commit_map.items() if new}
        for commit in git("rev-list", "--no-merges", "HEAD", cwd=out).decode().split():
            assert is_empty(repo.path, originals[commit]) or not is_empty(out, commit)

        again = write_config(root, out, root / "again", scenario)
        engine.rewrite(again)
        assert refs(again.output.repo) == refs(out)
