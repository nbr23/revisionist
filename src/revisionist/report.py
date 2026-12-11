import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from revisionist.engine import RewriteResult
from revisionist.gitio import Ident
from revisionist.scrub import display, redact
from revisionist.timeplan import Stamp


def to_dict(result: RewriteResult) -> dict[str, Any]:
    history = result.history
    events = result.events
    rules = result.ingestion.rules
    kept = sum(1 for new in result.commit_map.values() if new)
    return {
        "source": {"repo": str(history.repo), "branch": history.branch, "tip": history.tip},
        "output": str(result.output) if result.output else None,
        "commits": {
            "total": len(result.commit_map),
            "kept": kept,
            "pruned": len(result.commit_map) - kept,
        },
        "commit_map": result.commit_map,
        "dropped_paths": [
            {"commit": commit, "path": display(entry.path, rules), "reason": entry.reason}
            for commit, entries in result.dropped.items()
            for entry in entries
        ],
        "scrub": {
            "hits": dict(sorted(events.hits.items())),
            "scrubbed_paths": [
                {"commit": commit, "path": display(path, rules)}
                for commit, paths in events.scrubbed.items()
                for path in paths
            ],
            "messages": events.messages,
            "tags": [redact(tag, rules) for tag in events.tags],
            "binary_skipped": [
                {"commit": commit, "path": display(path, rules), "rules": list(ids)}
                for commit, entries in events.binary.items()
                for path, ids in entries
            ],
        },
        "metadata": {
            "stripped": [
                {"commit": commit, "path": display(path, rules), "removed": list(removed)}
                for commit, entries in events.stripped.items()
                for path, removed in entries
            ],
            "unchecked": [display(path, rules) for path in sorted(events.unchecked)],
        },
        "timestamps": _timestamps(result),
        "review": {
            "flagged": [
                {
                    "commit": flag.oid,
                    "reviewed": flag.reviewed,
                    "mentions": [display(name, rules) for name in flag.mentions],
                }
                for flag in result.flags
            ],
            "overridden": events.overridden,
            "stale_overrides": result.stale_overrides,
        },
        "trufflehog": {
            "findings": result.ingestion.findings,
            "warnings": [redact(warning, rules) for warning in result.ingestion.warnings],
        },
        "verification": {
            "passed": not result.violations,
            "violations": [
                {"check": v.check, "detail": redact(v.detail, rules)} for v in result.violations
            ],
        },
    }


def write(result: RewriteResult, path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(to_dict(result), f, indent=2)
        f.write("\n")


def summary(result: RewriteResult) -> str:
    history = result.history
    rules = result.ingestion.rules
    data = to_dict(result)
    commits = data["commits"]
    lines = [
        f"Source: {history.repo} ({history.branch} at {history.tip[:12]})",
        f"Output: {result.output or 'none (dry run)'}",
        f"Commits: {commits['total']} in, {commits['kept']} out, {commits['pruned']} pruned",
    ]
    counts = Counter(
        (entry.path, entry.reason) for entries in result.dropped.values() for entry in entries
    )
    if counts:
        lines.append(f"Dropped paths: {len(counts)}")
        for (path, reason), count in sorted(counts.items()):
            lines.append(f"  {display(path, rules)} (by {reason}, {count} commit(s))")
    lines.extend(_scrub_summary(result))
    lines.extend(_metadata_summary(result))
    timestamps = data["timestamps"]
    if timestamps["commits"] or timestamps["tags"]:
        lines.append(
            f"Timestamps: {len(timestamps['commits'])} commit(s) and "
            f"{len(timestamps['tags'])} tag(s) re-dated"
        )
    lines.extend(_review_summary(result))
    if result.ingestion.findings or result.ingestion.warnings:
        lines.append(f"TruffleHog findings: {result.ingestion.findings}")
    if result.ingestion.warnings:
        lines.append(f"Warnings: {len(result.ingestion.warnings)}")
        lines.extend(f"  {warning}" for warning in data["trufflehog"]["warnings"])
    if result.violations:
        lines.append(f"Verification: failed with {len(result.violations)} violation(s)")
        lines.extend(f"  {redact(str(violation), rules)}" for violation in result.violations)
    else:
        lines.append("Verification: passed")
    return "\n".join(lines)


def _scrub_summary(result: RewriteResult) -> list[str]:
    events = result.events
    lines = []
    if events.hits:
        changes = sum(len(paths) for paths in events.scrubbed.values())
        lines.append(
            f"Scrubbed: {sum(events.hits.values())} occurrence(s) in {changes} file change(s), "
            f"{len(events.messages)} commit message(s), {len(events.tags)} tag message(s)"
        )
        lines.extend(f"  rule {rule}: {count}" for rule, count in sorted(events.hits.items()))
    binary = sorted({path for entries in events.binary.values() for path, _ in entries})
    if binary:
        lines.append(f"Binary files left unscrubbed: {len(binary)}")
        lines.extend(f"  {display(path, result.ingestion.rules)}" for path in binary)
    return lines


def _metadata_summary(result: RewriteResult) -> list[str]:
    events = result.events
    rules = result.ingestion.rules
    removed: dict[bytes, set[str]] = {}
    for entries in events.stripped.values():
        for path, kinds in entries:
            removed.setdefault(path, set()).update(kinds)
    lines = []
    if removed:
        lines.append(f"Metadata stripped: {len(removed)} file(s)")
        lines.extend(
            f"  {display(path, rules)} ({', '.join(sorted(kinds))})"
            for path, kinds in sorted(removed.items())
        )
    if events.unchecked:
        lines.append(f"Binary files with unchecked metadata: {len(events.unchecked)}")
        lines.extend(f"  {display(path, rules)}" for path in sorted(events.unchecked))
    return lines


def _review_summary(result: RewriteResult) -> list[str]:
    lines = []
    if result.flags:
        pending = sum(1 for flag in result.flags if not flag.reviewed)
        hint = "; run revisionist review" if pending else ""
        lines.append(
            f"Messages flagged for review: {len(result.flags)} ({pending} not yet reviewed{hint})"
        )
    if result.events.overridden:
        lines.append(f"Messages overridden: {len(result.events.overridden)}")
    if result.stale_overrides:
        lines.append(
            f"Warning: {result.stale_overrides} message override(s) name commits not in the source"
        )
    return lines


def _timestamps(result: RewriteResult) -> dict[str, list[dict[str, Any]]]:
    dates = result.dates
    if dates is None:
        return {"commits": [], "tags": []}
    rules = result.ingestion.rules
    commits = []
    for commit in result.history.commits:
        if not result.commit_map.get(commit.oid):
            continue
        planned = dates.commits[commit.oid]
        changes = {
            role: _change(ident, stamp)
            for role, ident, stamp in (
                ("author", commit.author, planned.author),
                ("committer", commit.committer, planned.committer),
            )
            if Stamp(ident.timestamp, ident.offset) != stamp
        }
        if changes:
            commits.append({"commit": commit.oid, **changes})
    tags = []
    for tag in result.history.tags:
        stamp = dates.tags.get(os.fsencode(tag.name))
        if tag.tagger and stamp and Stamp(tag.tagger.timestamp, tag.tagger.offset) != stamp:
            tags.append({"tag": redact(tag.name, rules), "tagger": _change(tag.tagger, stamp)})
    return {"commits": commits, "tags": tags}


def _change(ident: Ident, stamp: Stamp) -> dict[str, str]:
    before = Stamp(ident.timestamp, ident.offset)
    return {"from": _raw(before), "to": _raw(stamp)}


def _raw(stamp: Stamp) -> str:
    return stamp.encode().decode(errors="backslashreplace")
