import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from revisionist import history as source_history
from revisionist import worker
from revisionist.config import Config
from revisionist.errors import RevisionistError
from revisionist.gitio import git, git_dir
from revisionist.history import History
from revisionist.verify import Violation, verify

NULL_OID = "0" * 40


class EngineError(RevisionistError):
    pass


class VerificationFailed(RevisionistError):
    def __init__(self, violations: tuple[Violation, ...]) -> None:
        super().__init__(f"verification failed with {len(violations)} violation(s)")
        self.violations = violations


@dataclass(frozen=True)
class RewriteResult:
    output: Path | None
    history: History
    commit_map: dict[str, str | None]
    violations: tuple[Violation, ...]


def rewrite(config: Config) -> RewriteResult:
    output = config.output.repo
    _check_output(output)
    history = source_history.read(config.source.repo, config.source.branch)
    staging = _make_staging(output)
    try:
        result = _build(config, history, staging)
        if result.violations:
            raise VerificationFailed(result.violations)
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return RewriteResult(output, history, result.commit_map, ())


def plan(config: Config) -> RewriteResult:
    history = source_history.read(config.source.repo, config.source.branch)
    with tempfile.TemporaryDirectory(prefix="revisionist-plan-") as tmp:
        result = _build(config, history, Path(tmp))
    return RewriteResult(None, history, result.commit_map, result.violations)


def _check_output(output: Path) -> None:
    if not output.parent.is_dir():
        raise EngineError(f"parent directory of output {output} does not exist")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise EngineError(f"output {output} already exists and is not an empty directory")


def _make_staging(output: Path) -> Path:
    while True:
        staging = output.parent / f".{output.name}.revisionist-{secrets.token_hex(4)}"
        try:
            staging.mkdir()
        except FileExistsError:
            continue
        return staging


def _build(config: Config, history: History, staging: Path) -> RewriteResult:
    _populate(history, staging)
    outcome = worker.run(worker.Job(repo=staging))
    if outcome.error:
        raise EngineError(f"{outcome.error}\n{outcome.log}".rstrip())
    commit_map = _read_commit_map(staging)
    _clean(staging)
    violations = tuple(verify(staging, config, history))
    return RewriteResult(staging, history, commit_map, violations)


def _populate(history: History, staging: Path) -> None:
    git("init", "-q", "-b", history.branch, ".", cwd=staging)
    refs = {history.ref: history.tip, **{t.ref: t.oid for t in history.tags}}
    refspecs = [f"+{ref}:{ref}" for ref in refs]
    git(
        "fetch",
        "-q",
        "--no-tags",
        "--no-write-fetch-head",
        "--update-head-ok",
        history.repo,
        *refspecs,
        cwd=staging,
    )
    listing = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=staging).decode()
    fetched = dict(line.split(" ", 1) for line in listing.splitlines())
    if fetched != refs:
        raise EngineError("source refs changed while reading; run again")


def _read_commit_map(staging: Path) -> dict[str, str | None]:
    lines = (git_dir(staging) / "filter-repo" / "commit-map").read_text().splitlines()
    mapping: dict[str, str | None] = {}
    for line in lines[1:]:
        old, new = line.split()
        mapping[old] = None if new == NULL_OID else new
    return mapping


def _clean(staging: Path) -> None:
    root = git_dir(staging)
    shutil.rmtree(root / "filter-repo")
    for name in ("FETCH_HEAD", "ORIG_HEAD"):
        (root / name).unlink(missing_ok=True)
    git("reflog", "expire", "--expire=now", "--all", cwd=staging)
    git("gc", "--quiet", "--prune=now", cwd=staging)
