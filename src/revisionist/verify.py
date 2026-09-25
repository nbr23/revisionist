from dataclasses import dataclass
from pathlib import Path

from revisionist.config import Config
from revisionist.errors import RevisionistError
from revisionist.gitio import (
    EMPTY_BLOB,
    GITLINK_MODE,
    GitError,
    all_objects,
    git,
    git_dir,
    git_ok,
    object_ids,
    tree_entries,
)
from revisionist.history import History
from revisionist.paths import PathMatcher
from revisionist.scrub import Rule, RuleSet, is_binary
from revisionist.trufflehog import scan

LEFTOVERS = ("filter-repo", "FETCH_HEAD", "ORIG_HEAD")


@dataclass(frozen=True)
class Violation:
    check: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.check}] {self.detail}"


def verify(
    repo: Path, config: Config, history: History, rules: RuleSet | None = None
) -> list[Violation]:
    if not repo.is_dir() or not git_ok("rev-parse", "--git-dir", cwd=repo):
        raise RevisionistError(f"{repo} is not a git repository")
    rules = config.scrub.rules if rules is None else rules
    return [
        *_fsck(repo),
        *_refs(repo, history),
        *_leftovers(repo),
        *_excluded_paths(repo, config.paths.exclude),
        *_excluded_content(repo, config, history),
        *_secrets(repo, config, rules),
        *_rescan(repo, config, history),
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


def _secrets(repo: Path, config: Config, rules: RuleSet) -> list[Violation]:
    scrub = config.scrub
    if not rules:
        return []
    violations = []
    for oid, kind, data in all_objects(repo):
        if kind in ("commit", "tag") and not scrub.messages:
            continue
        if kind == "blob" and scrub.binary == "skip" and is_binary(data):
            continue
        texts = _tree_names(data) if kind == "tree" else [data]
        for rule in rules.rules:
            if any(_leaks(rule, text) for text in texts):
                violations.append(
                    Violation("secrets", f"{kind} {oid} matches scrub rule {rule.id}")
                )
    return sorted(violations, key=lambda v: v.detail)


def _rescan(repo: Path, config: Config, history: History) -> list[Violation]:
    settings = config.trufflehog
    if not (settings.enabled and settings.rescan):
        return []
    findings = scan(repo, history.branch, settings)
    if settings.verified_only:
        findings = [f for f in findings if f.verified]
    details = sorted({f"{f.detector} finding in {f.location()}" for f in findings})
    return [Violation("trufflehog", detail) for detail in details]


def _leaks(rule: Rule, data: bytes) -> bool:
    if rule.regex is None:
        return rule.pattern in data
    return any(m.group() != m.expand(rule.replacement) for m in rule.regex.finditer(data))


def _tree_names(data: bytes) -> list[bytes]:
    names = []
    index = 0
    while index < len(data):
        space = data.index(b" ", index)
        nul = data.index(b"\0", space)
        names.append(data[space + 1 : nul])
        index = nul + 21
    return names


def _display(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")
