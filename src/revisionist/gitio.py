import os
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from revisionist.errors import RevisionistError

type Arg = str | bytes | os.PathLike[str]

EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
GITLINK_MODE = "160000"


class GitError(RevisionistError):
    pass


def git(
    *args: Arg, cwd: Path, input: bytes | None = None, env: Mapping[str, str] | None = None
) -> bytes:
    full_env = {**os.environ, **env} if env else None
    proc = subprocess.run(
        ["git", *args], cwd=cwd, input=input, capture_output=True, env=full_env, check=False
    )
    if proc.returncode != 0:
        command = " ".join(os.fsdecode(a) for a in args)
        stderr = proc.stderr.decode(errors="replace").strip()
        raise GitError(f"git {command} failed in {cwd}: {stderr}")
    return proc.stdout


def git_ok(*args: Arg, cwd: Path) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False).returncode == 0


def git_dir(repo: Path) -> Path:
    return Path(os.fsdecode(git("rev-parse", "--absolute-git-dir", cwd=repo).strip()))


def git_editor(cwd: Path) -> str:
    return os.fsdecode(git("var", "GIT_EDITOR", cwd=cwd).strip())


def check_mailmap(
    mailmap: Path, idents: Sequence[tuple[bytes, bytes]]
) -> list[tuple[bytes, bytes] | None]:
    if not idents:
        return []
    contacts = b"".join(
        (b"%s <%s>\n" % (name, email)) if name else (b"<%s>\n" % email) for name, email in idents
    )
    with tempfile.TemporaryDirectory(prefix="revisionist-mailmap-") as tmp:
        root = Path(tmp)
        git("init", "-q", "--bare", ".", cwd=root)
        output = git(
            "-c",
            f"mailmap.file={mailmap}",
            "-c",
            "mailmap.blob=",
            "check-mailmap",
            "--stdin",
            cwd=root,
            input=contacts,
        )
    mapped = []
    for (name, email), line in zip(idents, output.split(b"\n"), strict=False):
        lt = line.rindex(b"<")
        result = (line[:lt].strip(), line[lt + 1 :].removesuffix(b">").strip())
        mapped.append(None if result == (name.strip(), email.strip()) else result)
    return mapped


class CatFile:
    def __init__(self, repo: Path) -> None:
        self._proc = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def read(self, oid: str) -> tuple[str, bytes]:
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(oid.encode() + b"\n")
        self._proc.stdin.flush()
        header = self._proc.stdout.readline()
        if header.endswith(b" missing\n"):
            raise GitError(f"object {oid} is missing")
        _, kind, size = header.split()
        data = self._proc.stdout.read(int(size))
        self._proc.stdout.read(1)
        return kind.decode(), data

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.wait()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def all_objects(repo: Path) -> Iterator[tuple[str, str, bytes]]:
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch-all-objects", "--batch", "--unordered"],
        cwd=repo,
        stdout=subprocess.PIPE,
    )
    assert proc.stdout
    try:
        while header := proc.stdout.readline():
            oid, kind, size = header.split()
            data = proc.stdout.read(int(size))
            proc.stdout.read(1)
            yield oid.decode(), kind.decode(), data
    finally:
        proc.stdout.close()
        if proc.wait() != 0:
            raise GitError(f"git cat-file --batch-all-objects failed in {repo}")


def object_ids(repo: Path) -> Iterator[tuple[str, str]]:
    listing = git(
        "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)", cwd=repo
    )
    for line in listing.decode().splitlines():
        oid, kind = line.split()
        yield oid, kind


def tree_entries(repo: Path, tree: str) -> Iterator[tuple[str, str, bytes]]:
    listing = git("ls-tree", "-r", "-z", "--full-tree", tree, cwd=repo)
    for record in listing.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            yield mode, oid, path


@dataclass(frozen=True)
class Ident:
    name: bytes
    email: bytes
    timestamp: int
    offset: bytes


def parse_ident(value: bytes) -> Ident:
    try:
        gt = value.rindex(b">")
        lt = value.rindex(b"<", 0, gt)
        timestamp, offset = value[gt + 1 :].split()
        return Ident(value[:lt].removesuffix(b" "), value[lt + 1 : gt], int(timestamp), offset)
    except ValueError as e:
        raise GitError(f"malformed identity line: {value!r}") from e


def _headers(data: bytes) -> tuple[list[tuple[bytes, bytes]], bytes]:
    head, _, message = data.partition(b"\n\n")
    fields: list[tuple[bytes, bytes]] = []
    for line in head.split(b"\n"):
        if line.startswith(b" ") and fields:
            key, value = fields[-1]
            fields[-1] = (key, value + b"\n" + line[1:])
        else:
            key, _, value = line.partition(b" ")
            fields.append((key, value))
    return fields, message


@dataclass(frozen=True)
class RawCommit:
    tree: str
    parents: tuple[str, ...]
    author: Ident
    committer: Ident
    encoding: bytes | None
    message: bytes


def parse_commit(data: bytes) -> RawCommit:
    fields, message = _headers(data)
    values: dict[bytes, list[bytes]] = {}
    for key, value in fields:
        values.setdefault(key, []).append(value)
    return RawCommit(
        tree=values[b"tree"][0].decode(),
        parents=tuple(p.decode() for p in values.get(b"parent", [])),
        author=parse_ident(values[b"author"][0]),
        committer=parse_ident(values[b"committer"][0]),
        encoding=values.get(b"encoding", [None])[0],
        message=message,
    )


@dataclass(frozen=True)
class RawTag:
    object: str
    type: str
    name: bytes
    tagger: Ident | None
    message: bytes


def parse_tag(data: bytes) -> RawTag:
    fields, message = _headers(data)
    values = dict(fields)
    tagger = values.get(b"tagger")
    return RawTag(
        object=values[b"object"].decode(),
        type=values[b"type"].decode(),
        name=values[b"tag"],
        tagger=parse_ident(tagger) if tagger is not None else None,
        message=message,
    )
