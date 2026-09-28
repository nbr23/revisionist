import re
from dataclasses import dataclass
from pathlib import Path

from revisionist import policy as policy_module
from revisionist.fakerepo.manifest import Manifest, Reference
from revisionist.gitio import (
    CatFile,
    GitError,
    Ident,
    all_objects,
    git,
    object_ids,
    parse_commit,
    parse_tag,
    tree_entries,
)

NUMBER = re.compile(rb" \(#(\d+)\)$")


@dataclass(frozen=True)
class Problem:
    check: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.check}] {self.detail}"


def check(repo: Path, manifest: Manifest, *, reviewed: bool) -> list[Problem]:
    return [
        *_fsck(repo),
        *_refs(repo, manifest),
        *_secrets(repo, manifest),
        *_dropped(repo, manifest),
        *_identities(repo, manifest),
        *_times(repo, manifest),
        *(_mentions(repo, manifest) if reviewed else []),
        *_references(repo, manifest),
        *_tip(repo, manifest),
    ]


def same_refs(first: Path, second: Path) -> bool:
    return _ref_map(first) == _ref_map(second)


def _ref_map(repo: Path) -> dict[bytes, bytes]:
    listing = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo)
    return dict(line.rsplit(b" ", 1) for line in listing.splitlines())


def _values(manifest: Manifest) -> list[tuple[str, bytes]]:
    return [(secret.id, value) for secret in manifest.secrets for value in secret.values]


def _label(path: bytes, manifest: Manifest) -> str:
    if any(value in path for _, value in _values(manifest)):
        return "a path whose name holds a planted secret"
    return repr(path)


def _fsck(repo: Path) -> list[Problem]:
    try:
        git("fsck", "--strict", "--no-progress", cwd=repo)
    except GitError as e:
        return [Problem("fsck", str(e))]
    return []


def _refs(repo: Path, manifest: Manifest) -> list[Problem]:
    problems = []
    refs = _ref_map(repo)
    heads = sorted(r for r in refs if r.startswith(b"refs/heads/"))
    if heads != [f"refs/heads/{manifest.branch}".encode()]:
        problems.append(Problem("refs", f"expected only branch {manifest.branch}, found {heads}"))
    tags = sorted(
        r.removeprefix(b"refs/tags/").decode() for r in refs if r.startswith(b"refs/tags/")
    )
    if tags != sorted(manifest.expect.tags):
        problems.append(
            Problem("refs", f"expected tags {sorted(manifest.expect.tags)}, found {tags}")
        )
    for secret_id, value in _values(manifest):
        if any(value in ref for ref in refs):
            problems.append(Problem("secret", f"{secret_id} survives in a ref name"))
    return problems


def _secrets(repo: Path, manifest: Manifest) -> list[Problem]:
    values = _values(manifest)
    problems = []
    for oid, kind, data in all_objects(repo):
        for secret_id, value in values:
            if value in data:
                problems.append(Problem("secret", f"{secret_id} survives in {kind} {oid}"))
    return sorted(set(problems), key=str)


def _commits(repo: Path) -> list[str]:
    listing = git("rev-list", "--topo-order", "--reverse", "--all", cwd=repo)
    return listing.decode().split()


def _dropped(repo: Path, manifest: Manifest) -> list[Problem]:
    paths = manifest.dropped_paths
    blobs = manifest.dropped_blobs
    found: dict[bytes, list[str]] = {}
    for oid in _commits(repo):
        for _, _, path in tree_entries(repo, oid):
            if path in paths:
                found.setdefault(path, []).append(oid)
    problems = [
        Problem(
            "dropped",
            f"{_label(path, manifest)} is in {len(commits)} commit tree(s), first {commits[0]}",
        )
        for path, commits in sorted(found.items())
    ]
    for oid, kind in object_ids(repo):
        if kind == "blob" and oid in blobs:
            problems.append(Problem("dropped", f"dropped blob {oid} is in the object store"))
    return problems


def _idents(repo: Path) -> list[tuple[str, str, Ident]]:
    found = []
    with CatFile(repo) as cat:
        for oid in _commits(repo):
            raw = parse_commit(cat.read(oid)[1])
            found += [(oid, "author", raw.author), (oid, "committer", raw.committer)]
        for _, tag_oid, tag in _tags(repo, cat):
            if tag.tagger:
                found.append((tag_oid, "tagger", tag.tagger))
    return found


def _tags(repo: Path, cat: CatFile):
    listing = git(
        "for-each-ref", "--format=%(refname) %(objectname) %(objecttype)", "refs/tags", cwd=repo
    )
    for line in listing.decode().splitlines():
        ref, oid, kind = line.split()
        if kind == "tag":
            yield ref, oid, parse_tag(cat.read(oid)[1])


def _identities(repo: Path, manifest: Manifest) -> list[Problem]:
    retired = {entry.old.email.lower(): i for i, entry in enumerate(manifest.identities)}
    hits: dict[int, list[str]] = {}
    for oid, role, ident in _idents(repo):
        index = retired.get(ident.email.lower())
        if index is not None:
            hits.setdefault(index, []).append(f"{role} of {oid}")
    return [
        Problem(
            "identity",
            f"retired identity #{index} is still used {len(uses)} time(s), first as {uses[0]}",
        )
        for index, uses in sorted(hits.items())
    ]


def _times(repo: Path, manifest: Manifest) -> list[Problem]:
    p = manifest.policy
    policy = policy_module.build(p.zone, p.mode, p.business_days, p.business_hours, p.active_hours)
    cap = manifest.cap
    problems = []

    def stamp(label: str, ident: Ident) -> None:
        if not policy.is_allowed(ident.timestamp):
            problems.append(Problem("time", f"{label} is outside allowed time"))
        if ident.timestamp > cap:
            problems.append(Problem("time", f"{label} is later than the source's latest date"))

    committed: dict[str, int] = {}
    with CatFile(repo) as cat:
        for oid in _commits(repo):
            raw = parse_commit(cat.read(oid)[1])
            stamp(f"author of {oid}", raw.author)
            stamp(f"committer of {oid}", raw.committer)
            if raw.author.timestamp > raw.committer.timestamp:
                problems.append(Problem("time", f"{oid} is authored after it was committed"))
            for parent in raw.parents:
                if raw.committer.timestamp < committed[parent]:
                    problems.append(Problem("time", f"{oid} is committed before parent {parent}"))
            committed[oid] = raw.committer.timestamp
        for ref, _, tag in _tags(repo, cat):
            if tag.tagger is None:
                continue
            stamp(f"tagger of {ref}", tag.tagger)
            target = committed.get(tag.object)
            if target is not None and tag.tagger.timestamp < target:
                problems.append(Problem("time", f"{ref} is dated before its target"))
    return problems


def _mentions(repo: Path, manifest: Manifest) -> list[Problem]:
    names = sorted({mention.name for mention in manifest.mentions}, key=len, reverse=True)
    if not names:
        return []
    alternation = b"|".join(re.escape(name) for name in names)
    pattern = re.compile(rb"(?<![A-Za-z0-9_.-])(?:" + alternation + rb")(?![A-Za-z0-9_-])")
    problems = []
    with CatFile(repo) as cat:
        for oid in _commits(repo):
            for match in pattern.finditer(parse_commit(cat.read(oid)[1]).message):
                problems.append(Problem("mention", f"{oid} still mentions {match.group()!r}"))
    return problems


def _references(repo: Path, manifest: Manifest) -> list[Problem]:
    if not manifest.references:
        return []
    numbered: dict[int, list[str]] = {}
    messages: dict[str, bytes] = {}
    with CatFile(repo) as cat:
        for oid in _commits(repo):
            messages[oid] = parse_commit(cat.read(oid)[1]).message
            if match := NUMBER.search(messages[oid].split(b"\n", 1)[0]):
                numbered.setdefault(int(match.group(1)), []).append(oid)
        tags = {ref.removeprefix("refs/tags/"): tag.message for ref, _, tag in _tags(repo, cat)}
    problems = [
        Problem("reference", f"commit #{number} appears {len(oids)} times")
        for number, oids in sorted(numbered.items())
        if len(oids) > 1
    ]
    for index, reference in enumerate(manifest.references):
        problems += _reference(index, reference, numbered, messages, tags)
    return problems


def _reference(
    index: int,
    reference: Reference,
    numbered: dict[int, list[str]],
    messages: dict[str, bytes],
    tags: dict[str, bytes],
) -> list[Problem]:
    if reference.object == "tag":
        where, message = f"tag {reference.source}", tags.get(reference.source)
    else:
        where = f"commit #{reference.number}"
        found = numbered.get(reference.number) if reference.number else None
        message = messages[found[0]] if found else None
    if message is None:
        return [Problem("reference", f"reference {index}: {where} is missing")]
    old = _holds(message, reference.text)
    targets = numbered.get(reference.target_number)
    if not targets:
        problems = []
        if reference.kept:
            problems.append(
                Problem(
                    "reference", f"reference {index}: commit #{reference.target_number} is missing"
                )
            )
        if not old:
            problems.append(
                Problem(
                    "reference", f"reference {index} in {where} changed, but its target is gone"
                )
            )
        return problems
    new = targets[0].encode()[: len(reference.text)]
    if _holds(message, new) and (new == reference.text or not old):
        return []
    return [
        Problem(
            "reference",
            f"reference {index} in {where} does not name commit #{reference.target_number}"
            f" as {new.decode()}",
        )
    ]


def _holds(message: bytes, text: bytes) -> bool:
    return re.search(rb"\b" + text + rb"\b", message) is not None


def _tip(repo: Path, manifest: Manifest) -> list[Problem]:
    try:
        tip = git("rev-parse", "--verify", f"refs/heads/{manifest.branch}", cwd=repo)
    except GitError:
        return [Problem("tip", f"branch {manifest.branch} is missing")]
    tree = {path: blob for _, blob, path in tree_entries(repo, tip.decode().strip())}
    expected = set(manifest.expect.tip_paths)
    problems = [
        Problem("tip", f"{_label(path, manifest)} is missing from the tip")
        for path in sorted(expected - set(tree))
    ]
    problems += [
        Problem("tip", f"{_label(path, manifest)} should not be in the tip")
        for path in sorted(set(tree) - expected)
    ]
    for clean in manifest.expect.clean_blobs:
        if clean.path in tree and tree[clean.path] != clean.blob:
            problems.append(Problem("tip", f"{_label(clean.path, manifest)} changed content"))
    return problems
