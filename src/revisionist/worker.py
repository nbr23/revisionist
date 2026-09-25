import contextlib
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from revisionist.errors import RevisionistError
from revisionist.gitio import GITLINK_MODE
from revisionist.paths import PathMatcher


@dataclass(frozen=True)
class Job:
    repo: Path
    exclude: PathMatcher = field(default_factory=PathMatcher)
    excluded_blobs: frozenset[bytes] = frozenset()
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Outcome:
    error: str | None
    log: str
    content_drops: dict[str, tuple[bytes, ...]] = field(default_factory=dict)


def run(job: Job) -> Outcome:
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        return pool.submit(_child, job).result()


def _child(job: Job) -> Outcome:
    callbacks = _Callbacks(job)
    with tempfile.TemporaryFile() as log:
        with _redirect_fds(log.fileno()):
            error = _filter(job, callbacks)
        log.seek(0)
        return Outcome(
            error=error,
            log=log.read().decode(errors="replace"),
            content_drops=callbacks.content_drops,
        )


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


class _Callbacks:
    def __init__(self, job: Job) -> None:
        self._job = job
        self._gitlink = GITLINK_MODE.encode()
        self._pending: list[bytes] = []
        self.content_drops: dict[str, tuple[bytes, ...]] = {}

    def filename(self, filename: bytes) -> bytes | None:
        return None if self._job.exclude.matches(filename) else filename

    def file_info(
        self, filename: bytes, mode: bytes, blob_id: bytes, value: Any
    ) -> tuple[bytes, bytes | None, bytes]:
        if mode != self._gitlink and blob_id in self._job.excluded_blobs:
            self._pending.append(filename)
            return filename, None, blob_id
        return filename, mode, blob_id

    def commit(self, commit: Any, metadata: dict[str, Any]) -> None:
        if self._pending:
            self.content_drops[commit.original_id.decode()] = tuple(self._pending)
            self._pending.clear()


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
        ).run()
    except SystemExit as e:
        return f"git-filter-repo exited: {e.code}"
    except RevisionistError as e:
        return str(e)
    return None
