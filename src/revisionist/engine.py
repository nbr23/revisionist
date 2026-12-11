import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from revisionist import history as source_history
from revisionist import paths, review, timeplan, trufflehog, worker
from revisionist.config import Config
from revisionist.errors import RevisionistError
from revisionist.gitio import check_mailmap, git, git_dir
from revisionist.history import History
from revisionist.paths import DroppedPath
from revisionist.scrub import RuleSet, display, redact
from revisionist.timeplan import TimePlan
from revisionist.verify import Violation, verify

NULL_OID = "0" * 40


class EngineError(RevisionistError):
    pass


@dataclass(frozen=True)
class RewriteResult:
    output: Path | None
    history: History
    commit_map: dict[str, str | None]
    dropped: dict[str, tuple[DroppedPath, ...]]
    events: worker.Events
    ingestion: trufflehog.Ingestion
    violations: tuple[Violation, ...]
    dates: TimePlan | None = None
    flags: tuple[review.Flag, ...] = ()
    stale_overrides: int = 0


class VerificationFailed(RevisionistError):
    def __init__(self, result: RewriteResult) -> None:
        super().__init__(f"verification failed with {len(result.violations)} violation(s)")
        self.result = result


def rewrite(config: Config) -> RewriteResult:
    output = config.output.repo
    _check_output(output)
    history = source_history.read(config.source.repo, config.source.branch)
    ingestion = trufflehog.ingest(config, history)
    staging = _make_staging(output)
    try:
        result = _build(config, history, ingestion, staging)
        if result.violations:
            raise VerificationFailed(replace(result, output=None))
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return replace(result, output=output)


def plan(config: Config) -> RewriteResult:
    history = source_history.read(config.source.repo, config.source.branch)
    ingestion = trufflehog.ingest(config, history)
    with tempfile.TemporaryDirectory(prefix="revisionist-plan-") as tmp:
        result = _build(config, history, ingestion, Path(tmp))
    return replace(result, output=None)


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


def _build(
    config: Config, history: History, ingestion: trufflehog.Ingestion, staging: Path
) -> RewriteResult:
    overrides = review.load(config.messages.overrides)
    _populate(history, staging)
    job = _job(config, history, ingestion, staging, overrides)
    outcome = worker.run(job)
    if outcome.error:
        raise EngineError(redact(f"{outcome.error}\n{outcome.log}".rstrip(), job.rules))
    if config.scrub.binary == "fail" and outcome.events.binary:
        raise EngineError(_binary_failure(outcome.events.binary, job.rules))
    commit_map = _read_commit_map(staging)
    if not any(commit_map.values()):
        raise EngineError(f"every commit on {history.branch} would be pruned; nothing to write")
    _clean(staging)
    violations = tuple(verify(staging, config, history, ingestion.rules))
    dropped = _dropped(config, history, outcome.events)
    flags = review.flag(history, commit_map, dropped, outcome.events.scrubbed, overrides)
    known = {commit.oid for commit in history.commits}
    return RewriteResult(
        staging,
        history,
        commit_map,
        dropped,
        outcome.events,
        ingestion,
        violations,
        job.dates,
        flags,
        sum(1 for oid in overrides if oid not in known),
    )


def _job(
    config: Config,
    history: History,
    ingestion: trufflehog.Ingestion,
    staging: Path,
    overrides: review.Overrides,
) -> worker.Job:
    matcher = config.paths.exclude
    blobs = paths.excluded_blobs(history.commits, matcher) if config.paths.follow_content else ()
    known = {commit.oid for commit in history.commits}
    return worker.Job(
        repo=staging,
        exclude=matcher,
        excluded_blobs=frozenset(blob.encode() for blob in blobs),
        rules=ingestion.rules,
        scrub_messages=config.scrub.messages,
        strip_metadata=config.scrub.metadata == "strip",
        dates=timeplan.plan(history.commits, history.tags, config.time) if config.time else None,
        messages={
            oid: message.encode()
            for oid, message in overrides.items()
            if message is not None and oid in known
        },
        identities=_identities(config, history),
    )


def _identities(config: Config, history: History) -> dict[worker.Person, worker.Person]:
    mailmap = config.identity.mailmap
    if mailmap is None:
        return {}
    people = {(i.name, i.email) for c in history.commits for i in (c.author, c.committer)}
    people |= {(t.tagger.name, t.tagger.email) for t in history.tags if t.tagger}
    ordered = sorted(people)
    return {
        person: mapped
        for person, mapped in zip(ordered, check_mailmap(mailmap, ordered))
        if mapped is not None
    }


def _binary_failure(
    binary: dict[str, tuple[tuple[bytes, tuple[str, ...]], ...]], rules: RuleSet
) -> str:
    found: dict[bytes, set[str]] = {}
    for entries in binary.values():
        for path, rule_ids in entries:
            found.setdefault(path, set()).update(rule_ids)
    lines = [
        f"  {display(path, rules)} (rules: {', '.join(sorted(ids))})"
        for path, ids in sorted(found.items())
    ]
    return "\n".join(
        [
            "binary files match scrub rules and cannot be scrubbed safely;",
            'exclude them under [paths] or set scrub.binary = "skip":',
            *lines,
        ]
    )


def _dropped(
    config: Config, history: History, events: worker.Events
) -> dict[str, tuple[DroppedPath, ...]]:
    by_pattern = paths.dropped_by_pattern(history.commits, config.paths.exclude)
    dropped = {}
    for commit in history.commits:
        entries = [DroppedPath(p, "pattern") for p in by_pattern.get(commit.oid, ())]
        entries += [DroppedPath(p, "content") for p in events.content_drops.get(commit.oid, ())]
        if entries:
            dropped[commit.oid] = tuple(entries)
    return dropped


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
