import os
from dataclasses import dataclass
from pathlib import Path

from revisionist.errors import RevisionistError
from revisionist.gitio import CatFile, Ident, git, git_ok, parse_commit, parse_tag


class HistoryError(RevisionistError):
    pass


@dataclass(frozen=True)
class Change:
    status: str
    path: bytes
    mode: str
    blob: str


@dataclass(frozen=True)
class Commit:
    oid: str
    parents: tuple[str, ...]
    author: Ident
    committer: Ident
    message: bytes
    changes: tuple[Change, ...]
    encoding: bytes | None = None


@dataclass(frozen=True)
class Tag:
    ref: str
    oid: str
    target: str
    tagger: Ident | None
    message: bytes | None

    @property
    def name(self) -> str:
        return self.ref.removeprefix("refs/tags/")


@dataclass(frozen=True)
class History:
    repo: Path
    branch: str
    tip: str
    commits: tuple[Commit, ...]
    tags: tuple[Tag, ...]

    @property
    def ref(self) -> str:
        return f"refs/heads/{self.branch}"


def read(repo: Path, branch: str | None) -> History:
    if not repo.is_dir() or not git_ok("rev-parse", "--git-dir", cwd=repo):
        raise HistoryError(f"source {repo} is not a git repository")
    object_format = git("rev-parse", "--show-object-format", cwd=repo).strip().decode()
    if object_format != "sha1":
        raise HistoryError(f"source uses {object_format} objects; only sha1 is supported")
    branch = branch or _head_branch(repo)
    ref = f"refs/heads/{branch}"
    if not git_ok("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=repo):
        if not git("for-each-ref", "--count=1", "refs/heads", cwd=repo).strip():
            raise HistoryError(f"source {repo} has no commits")
        raise HistoryError(f"branch {branch} not found in {repo}")
    tip = git("rev-parse", ref, cwd=repo).strip().decode()
    with CatFile(repo) as cat:
        commits = tuple(_commits(repo, ref, cat))
        tags = tuple(_tags(repo, ref, cat))
    return History(repo=repo, branch=branch, tip=tip, commits=commits, tags=tags)


def _head_branch(repo: Path) -> str:
    if not git_ok("symbolic-ref", "--quiet", "HEAD", cwd=repo):
        raise HistoryError("source HEAD is detached; set source.branch")
    return git("symbolic-ref", "--short", "HEAD", cwd=repo).strip().decode()


def _commits(repo: Path, ref: str, cat: CatFile) -> list[Commit]:
    listing = git("rev-list", "--date-order", "--reverse", "--parents", ref, cwd=repo)
    commits = []
    for line in listing.decode().splitlines():
        oid, *parents = line.split()
        _, data = cat.read(oid)
        raw = parse_commit(data)
        commits.append(
            Commit(
                oid=oid,
                parents=tuple(parents),
                author=raw.author,
                committer=raw.committer,
                message=raw.message,
                changes=_changes(repo, oid, parents[0] if parents else None),
                encoding=raw.encoding,
            )
        )
    return commits


def _changes(repo: Path, oid: str, parent: str | None) -> tuple[Change, ...]:
    base = [parent, oid] if parent else ["--root", oid]
    output = git("diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", *base, cwd=repo)
    fields = output.split(b"\0")
    changes = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        old_mode, new_mode, old_blob, new_blob, status = meta.lstrip(b":").decode().split()
        deleted = status == "D"
        changes.append(
            Change(
                status=status,
                path=path,
                mode=old_mode if deleted else new_mode,
                blob=old_blob if deleted else new_blob,
            )
        )
    return tuple(changes)


def _tags(repo: Path, ref: str, cat: CatFile) -> list[Tag]:
    listing = git(
        "for-each-ref",
        "--merged",
        ref,
        "--format=%(refname)%00%(objectname)%00%(objecttype)",
        "refs/tags",
        cwd=repo,
    )
    tags = []
    for line in listing.split(b"\n"):
        if not line:
            continue
        refname, oid, kind = (os.fsdecode(f) for f in line.split(b"\0"))
        if kind == "commit":
            tags.append(Tag(ref=refname, oid=oid, target=oid, tagger=None, message=None))
            continue
        _, data = cat.read(oid)
        raw = parse_tag(data)
        if raw.type != "commit":
            raise HistoryError(f"tag {refname} points at a {raw.type}; only commits are supported")
        tags.append(
            Tag(ref=refname, oid=oid, target=raw.object, tagger=raw.tagger, message=raw.message)
        )
    return tags
