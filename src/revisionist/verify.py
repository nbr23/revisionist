from dataclasses import dataclass
from pathlib import Path

from revisionist.config import Config
from revisionist.errors import RevisionistError
from revisionist.gitio import (
    EMPTY_BLOB,
    GITLINK_MODE,
    GitError,
    git,
    git_dir,
    git_ok,
    object_ids,
    tree_entries,
)
from revisionist.history import History
from revisionist.paths import PathMatcher

LEFTOVERS = ("filter-repo", "FETCH_HEAD", "ORIG_HEAD")


@dataclass(frozen=True)
class Violation:
    check: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.check}] {self.detail}"


def verify(repo: Path, config: Config, history: History) -> list[Violation]:
    if not repo.is_dir() or not git_ok("rev-parse", "--git-dir", cwd=repo):
        raise RevisionistError(f"{repo} is not a git repository")
    return [
        *_fsck(repo),
        *_refs(repo, history),
        *_leftovers(repo),
        *_excluded_paths(repo, config.paths.exclude),
        *_excluded_content(repo, config, history),
    ]


def _fsck(repo: Path) -> list[Violation]:
    try:
        git("fsck", "--strict", "--no-progress", "--no-dangling", cwd=repo)
    except GitError as e:
        return [Violation("fsck", str(e))]
    return []


def _refs(repo: Path, history: History) -> list[Violation]:
    listing = git("for-each-ref", "--format=%(refname)", cwd=repo).decode()
    refs = set(listing.splitlines())
    allowed = {history.ref, *(t.ref for t in history.tags)}
    violations = [Violation("refs", f"unexpected ref {r}") for r in sorted(refs - allowed)]
    if history.ref not in refs:
        violations.append(Violation("refs", f"branch {history.ref} is missing"))
    head = git("symbolic-ref", "-q", "HEAD", cwd=repo).strip().decode()
    if head != history.ref:
        violations.append(Violation("refs", f"HEAD points at {head}, expected {history.ref}"))
    return violations


def _leftovers(repo: Path) -> list[Violation]:
    root = git_dir(repo)
    return [
        Violation("leftovers", f"{name} is present") for name in LEFTOVERS if (root / name).exists()
    ]


def _trees(repo: Path, *revs: str) -> dict[str, str]:
    listing = git("log", "--format=%T %H", *revs, cwd=repo).decode()
    trees: dict[str, str] = {}
    for line in listing.splitlines():
        tree, commit = line.split()
        trees.setdefault(tree, commit)
    return trees


def _excluded_paths(repo: Path, matcher: PathMatcher) -> list[Violation]:
    if not matcher.patterns:
        return []
    found: dict[bytes, str] = {}
    for tree, commit in _trees(repo, "--all").items():
        for _, _, path in tree_entries(repo, tree):
            if matcher.matches(path):
                found.setdefault(path, commit)
    return [
        Violation("paths", f"excluded path {_display(path)} is present, e.g. in commit {commit}")
        for path, commit in sorted(found.items())
    ]


def _excluded_content(repo: Path, config: Config, history: History) -> list[Violation]:
    matcher = config.paths.exclude
    if not matcher.patterns or not config.paths.follow_content:
        return []
    forbidden = {
        oid
        for tree in _trees(history.repo, history.ref)
        for mode, oid, path in tree_entries(history.repo, tree)
        if mode != GITLINK_MODE and matcher.matches(path)
    }
    forbidden.discard(EMPTY_BLOB)
    present = {oid for oid, kind in object_ids(repo) if kind == "blob"}
    return [
        Violation("content", f"blob {oid} from an excluded path is present")
        for oid in sorted(present & forbidden)
    ]


def _display(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")
