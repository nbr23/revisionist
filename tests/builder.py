import hashlib
import itertools
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from revisionist.gitio import git, git_ok

START = 1_704_110_400


@dataclass(frozen=True)
class File:
    data: bytes
    mode: str = "100644"


@dataclass(frozen=True)
class Symlink:
    target: bytes


@dataclass(frozen=True)
class Gitlink:
    commit: str


@dataclass(frozen=True)
class Person:
    name: str
    email: str


AUTHOR = Person("Ada Author", "ada@example.com")

type Content = bytes | str | File | Symlink | Gitlink
type Entry = tuple[str, str, str]
type When = int | str | tuple[int, str]


def _bytes(value: str | bytes) -> bytes:
    return value.encode() if isinstance(value, str) else value


def _offset(dt: datetime) -> str:
    delta = dt.utcoffset()
    assert delta is not None, f"{dt} has no UTC offset"
    minutes = int(delta.total_seconds()) // 60
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}"


def parse_when(value: When) -> tuple[int, str]:
    if isinstance(value, tuple):
        return value
    if isinstance(value, int):
        return value, "+0000"
    dt = datetime.fromisoformat(value)
    return int(dt.timestamp()), _offset(dt)


class RepoBuilder:
    def __init__(
        self, path: Path, *, branch: str = "main", object_format: str = "sha1", bare: bool = False
    ) -> None:
        path.mkdir(parents=True, exist_ok=True)
        options = ["--bare"] if bare else []
        git("init", "-q", "-b", branch, f"--object-format={object_format}", *options, ".", cwd=path)
        self.path = path
        self.branch = branch
        self._ticks = itertools.count()
        self._blobs: dict[bytes, str] = {}

    def git(self, *args: str | bytes, input: bytes | None = None) -> bytes:
        return git(*args, cwd=self.path, input=input)

    def tip(self, branch: str | None = None) -> str | None:
        ref = f"refs/heads/{branch or self.branch}"
        if not git_ok("rev-parse", "--verify", "--quiet", ref, cwd=self.path):
            return None
        return self.rev(ref)

    def rev(self, name: str) -> str:
        return self.git("rev-parse", "--verify", f"{name}^{{commit}}").strip().decode()

    def tree_of(self, commit: str) -> dict[bytes, Entry]:
        listing = self.git("ls-tree", "-r", "-z", "--full-tree", commit)
        entries = {}
        for record in listing.split(b"\0"):
            if not record:
                continue
            meta, path = record.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            entries[path] = (mode, kind, oid)
        return entries

    def commit(
        self,
        files: Mapping[str | bytes, Content | None] | None = None,
        *,
        message: str | bytes = "commit\n",
        branch: str | None = None,
        parents: Sequence[str] | None = None,
        when: When | None = None,
        author_when: When | None = None,
        author: Person = AUTHOR,
        committer: Person | None = None,
        encoding: str | None = None,
    ) -> str:
        branch = branch or self.branch
        if parents is None:
            tip = self.tip(branch)
            parents = [tip] if tip else []
        tree = self.tree_of(parents[0]) if parents else {}
        self._apply(tree, files)
        return self._commit(
            tree, parents, branch, message, when, author_when, author, committer or author, encoding
        )

    def merge(
        self,
        *others: str,
        files: Mapping[str | bytes, Content | None] | None = None,
        message: str | bytes = "merge\n",
        branch: str | None = None,
        when: When | None = None,
        author: Person = AUTHOR,
    ) -> str:
        branch = branch or self.branch
        ours = self.tip(branch)
        assert ours, f"branch {branch} has no commits"
        theirs = [self.rev(o) for o in others]
        tree = self.tree_of(ours)
        for other in theirs:
            base_oid = self.git("merge-base", ours, other).strip().decode()
            base, incoming = self.tree_of(base_oid), self.tree_of(other)
            for path in set(base) | set(incoming):
                before, after = base.get(path), incoming.get(path)
                if after != before and tree.get(path) == before:
                    if after is None:
                        tree.pop(path, None)
                    else:
                        tree[path] = after
        self._apply(tree, files)
        return self._commit(
            tree, [ours, *theirs], branch, message, when, None, author, author, None
        )

    def create_branch(self, name: str, at: str | None = None) -> None:
        target = at or self.tip()
        assert target
        self.git("update-ref", f"refs/heads/{name}", target)

    def tag(
        self,
        name: str,
        target: str | None = None,
        *,
        message: str | bytes | None = None,
        when: When | None = None,
        tagger: Person = AUTHOR,
    ) -> str:
        target = target or self.tip()
        assert target
        if message is None:
            self.git("update-ref", f"refs/tags/{name}", target)
            return target
        ts, tz = self._when(when)
        body = (
            f"object {target}\ntype commit\ntag {name}\n"
            f"tagger {tagger.name} <{tagger.email}> {ts} {tz}\n\n"
        ).encode() + _bytes(message)
        oid = self.git("mktag", input=body).strip().decode()
        self.git("update-ref", f"refs/tags/{name}", oid)
        return oid

    def _apply(
        self, tree: dict[bytes, Entry], files: Mapping[str | bytes, Content | None] | None
    ) -> None:
        for path, content in (files or {}).items():
            key = _bytes(path)
            if content is None:
                tree.pop(key, None)
            else:
                tree[key] = self._entry(content)

    def _entry(self, content: Content) -> Entry:
        match content:
            case File(data, mode):
                return mode, "blob", self._blob(data)
            case Symlink(target):
                return "120000", "blob", self._blob(target)
            case Gitlink(commit):
                return "160000", "commit", commit
            case _:
                return "100644", "blob", self._blob(_bytes(content))

    def _blob(self, data: bytes) -> str:
        if data not in self._blobs:
            self._blobs[data] = (
                self.git("hash-object", "-w", "--stdin", input=data).strip().decode()
            )
        return self._blobs[data]

    def _write_tree(self, entries: Mapping[bytes, Entry]) -> str:
        children: dict[bytes, dict[bytes, Entry]] = {}
        records = []
        for path, (mode, kind, oid) in entries.items():
            head, sep, rest = path.partition(b"/")
            if sep:
                children.setdefault(head, {})[rest] = (mode, kind, oid)
            else:
                records.append(f"{mode} {kind} {oid}\t".encode() + head)
        for name, sub in children.items():
            records.append(f"040000 tree {self._write_tree(sub)}\t".encode() + name)
        listing = b"".join(record + b"\0" for record in records)
        return self.git("mktree", "-z", "--missing", input=listing).strip().decode()

    def _when(self, value: When | None) -> tuple[int, str]:
        if value is None:
            return START + 3600 * next(self._ticks), "+0000"
        return parse_when(value)

    def _commit(
        self,
        tree: Mapping[bytes, Entry],
        parents: Sequence[str],
        branch: str,
        message: str | bytes,
        when: When | None,
        author_when: When | None,
        author: Person,
        committer: Person,
        encoding: str | None,
    ) -> str:
        committed = self._when(when)
        authored = parse_when(author_when) if author_when is not None else committed
        env = {
            "GIT_AUTHOR_NAME": author.name,
            "GIT_AUTHOR_EMAIL": author.email,
            "GIT_AUTHOR_DATE": f"@{authored[0]} {authored[1]}",
            "GIT_COMMITTER_NAME": committer.name,
            "GIT_COMMITTER_EMAIL": committer.email,
            "GIT_COMMITTER_DATE": f"@{committed[0]} {committed[1]}",
        }
        options = ["-c", f"i18n.commitEncoding={encoding}"] if encoding else []
        args = [*options, "commit-tree", self._write_tree(tree)]
        for parent in parents:
            args += ["-p", parent]
        oid = git(*args, cwd=self.path, input=_bytes(message), env=env).strip().decode()
        self.git("update-ref", f"refs/heads/{branch}", oid)
        return oid


def digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        h.update(os.fsencode(path.relative_to(root)) + b"\0" + oct(info.st_mode).encode())
        if path.is_symlink():
            h.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()
