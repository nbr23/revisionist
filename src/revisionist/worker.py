import contextlib
import os
import re
import sys
import tempfile
import traceback
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from revisionist import metadata
from revisionist.errors import RevisionistError
from revisionist.gitio import GITLINK_MODE
from revisionist.paths import PathMatcher
from revisionist.scrub import RuleSet, is_binary
from revisionist.timeplan import TimePlan

HASH = re.compile(rb"\b[0-9a-f]{7,40}\b")

type Person = tuple[bytes, bytes]


@dataclass(frozen=True)
class Job:
    repo: Path
    exclude: PathMatcher = field(default_factory=PathMatcher)
    excluded_blobs: frozenset[bytes] = frozenset()
    rules: RuleSet = field(default_factory=RuleSet)
    scrub_messages: bool = True
    strip_metadata: bool = True
    dates: TimePlan | None = None
    messages: dict[str, bytes] = field(default_factory=dict)
    identities: dict[Person, Person] = field(default_factory=dict)
    options: tuple[str, ...] = ()


@dataclass
class Events:
    content_drops: dict[str, tuple[bytes, ...]] = field(default_factory=dict)
    scrubbed: dict[str, tuple[bytes, ...]] = field(default_factory=dict)
    binary: dict[str, tuple[tuple[bytes, tuple[str, ...]], ...]] = field(default_factory=dict)
    stripped: dict[str, tuple[tuple[bytes, tuple[str, ...]], ...]] = field(default_factory=dict)
    unchecked: set[bytes] = field(default_factory=set)
    messages: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    overridden: list[str] = field(default_factory=list)
    hits: Counter[str] = field(default_factory=Counter)


@dataclass(frozen=True)
class Outcome:
    error: str | None
    log: str
    events: Events = field(default_factory=Events)


def run(job: Job) -> Outcome:
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        return pool.submit(_child, job).result()


def _child(job: Job) -> Outcome:
    callbacks = _Callbacks(job)
    with tempfile.TemporaryFile() as log:
        with _redirect_fds(log.fileno()):
            error = _filter(job, callbacks)
        log.seek(0)
        return Outcome(error, log.read().decode(errors="replace"), callbacks.events)


@contextlib.contextmanager
def _redirect_fds(target: int):
    saved = [os.dup(1), os.dup(2)]
    os.dup2(target, 1)
    os.dup2(target, 2)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in saved:
            os.close(fd)


@dataclass(frozen=True)
class _Scrubbed:
    blob_id: bytes | int
    changed: bool
    binary_rules: tuple[str, ...]
    removed: tuple[str, ...] = ()
    unchecked: bool = False


class _Callbacks:
    def __init__(self, job: Job) -> None:
        self._job = job
        self._gitlink = GITLINK_MODE.encode()
        self._cache: dict[bytes, _Scrubbed] = {}
        self._dropped: list[bytes] = []
        self._scrubbed: list[bytes] = []
        self._binary: list[tuple[bytes, tuple[str, ...]]] = []
        self._stripped: list[tuple[bytes, tuple[str, ...]]] = []
        self.events = Events()

    def filename(self, filename: bytes) -> bytes | None:
        return None if self._job.exclude.matches(filename) else filename

    def file_info(
        self, filename: bytes, mode: bytes, blob_id: bytes, value: Any
    ) -> tuple[bytes, bytes | None, bytes | int]:
        if mode == self._gitlink:
            return filename, mode, blob_id
        if blob_id in self._job.excluded_blobs:
            self._dropped.append(filename)
            return filename, None, blob_id
        if not (self._job.rules or self._job.strip_metadata):
            return filename, mode, blob_id
        result = self._cache.get(blob_id)
        if result is None:
            result = self._scrub_blob(blob_id, value)
            self._cache[blob_id] = result
        if result.changed:
            self._scrubbed.append(filename)
        if result.binary_rules:
            self._binary.append((filename, result.binary_rules))
        if result.removed:
            self._stripped.append((filename, result.removed))
        if result.unchecked:
            self.events.unchecked.add(filename)
        return filename, mode, result.blob_id

    def _scrub_blob(self, blob_id: bytes, value: Any) -> _Scrubbed:
        data = value.get_contents_by_identifier(blob_id)
        stripped = metadata.strip(data) if self._job.strip_metadata else None
        removed: tuple[str, ...] = ()
        if stripped:
            data, removed = stripped.data, stripped.removed
        if is_binary(data):
            unchecked = self._job.strip_metadata and stripped is None
            new_id = value.insert_file_with_contents(data) if removed else blob_id
            return _Scrubbed(new_id, False, self._job.rules.matching(data), removed, unchecked)
        scrubbed, hits = self._job.rules.scrub(data)
        self.events.hits.update(hits)
        if not (hits or removed):
            return _Scrubbed(blob_id, False, ())
        return _Scrubbed(value.insert_file_with_contents(scrubbed), bool(hits), (), removed)

    def commit(self, commit: Any, metadata: dict[str, Any]) -> None:
        oid = commit.original_id.decode()
        for target, pending in (
            (self.events.content_drops, self._dropped),
            (self.events.scrubbed, self._scrubbed),
            (self.events.binary, self._binary),
            (self.events.stripped, self._stripped),
        ):
            if pending:
                target[oid] = tuple(pending)
                pending.clear()
        override = self._job.messages.get(oid)
        if override is not None:
            commit.message = _translate(override, metadata)
            self.events.overridden.append(oid)
        if self._scrub_message(commit):
            self.events.messages.append(oid)
        commit.author_name, commit.author_email = self._person(
            commit.author_name, commit.author_email
        )
        commit.committer_name, commit.committer_email = self._person(
            commit.committer_name, commit.committer_email
        )
        if self._job.dates is not None:
            planned = self._job.dates.commits[oid]
            commit.author_date = planned.author.encode()
            commit.committer_date = planned.committer.encode()

    def tag(self, tag: Any, metadata: dict[str, Any]) -> None:
        tag.message = _translate(tag.message, metadata)
        if tag.tagger_name is not None:
            tag.tagger_name, tag.tagger_email = self._person(tag.tagger_name, tag.tagger_email)
        if self._job.dates is not None and tag.ref in self._job.dates.tags:
            tag.tagger_date = self._job.dates.tags[tag.ref].encode()
        if self._scrub_message(tag):
            self.events.tags.append(tag.ref.decode(errors="backslashreplace"))

    def _person(self, name: bytes, email: bytes) -> Person:
        return self._job.identities.get((name, email), (name, email))

    def _scrub_message(self, obj: Any) -> bool:
        if not (self._job.scrub_messages and self._job.rules):
            return False
        obj.message, hits = self._job.rules.scrub(obj.message)
        self.events.hits.update(hits)
        return bool(hits)


def _translate(message: bytes, metadata: dict[str, Any]) -> bytes:
    rename = metadata["commit_rename_func"]
    return HASH.sub(lambda match: rename(match.group()), message)


def _filter(job: Job, callbacks: _Callbacks) -> str | None:
    import git_filter_repo as fr

    os.chdir(job.repo)
    try:
        args = fr.FilteringOptions.parse_args(["--force", "--quiet", *job.options])
        fr.RepoFilter(
            args,
            filename_callback=callbacks.filename,
            file_info_callback=callbacks.file_info,
            commit_callback=callbacks.commit,
            tag_callback=callbacks.tag,
        ).run()
    except SystemExit as e:
        return f"git-filter-repo exited: {e.code}"
    except RevisionistError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return f"{type(e).__name__}: {e}"
    return None
