import contextlib
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

from revisionist.errors import RevisionistError


@dataclass(frozen=True)
class Job:
    repo: Path
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Outcome:
    error: str | None
    log: str


def run(job: Job) -> Outcome:
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        return pool.submit(_child, job).result()


def _child(job: Job) -> Outcome:
    with tempfile.TemporaryFile() as log:
        with _redirect_fds(log.fileno()):
            error = _filter(job)
        log.seek(0)
        return Outcome(error=error, log=log.read().decode(errors="replace"))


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


def _filter(job: Job) -> str | None:
    import git_filter_repo as fr

    os.chdir(job.repo)
    try:
        args = fr.FilteringOptions.parse_args(["--force", "--quiet", *job.options])
        fr.RepoFilter(args).run()
    except SystemExit as e:
        return f"git-filter-repo exited: {e.code}"
    except RevisionistError as e:
        return str(e)
    return None
