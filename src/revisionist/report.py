import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from revisionist.engine import RewriteResult
from revisionist.gitio import Ident
from revisionist.timeplan import Stamp


def _display(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")


def to_dict(result: RewriteResult) -> dict[str, Any]:
    history = result.history
    events = result.events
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
            {"commit": commit, "path": _display(entry.path), "reason": entry.reason}
            for commit, entries in result.dropped.items()
            for entry in entries
        ],
        "scrub": {
            "hits": dict(sorted(events.hits.items())),
            "scrubbed_paths": [
                {"commit": commit, "path": _display(path)}
                for commit, paths in events.scrubbed.items()
                for path in paths
            ],
            "messages": events.messages,
            "tags": events.tags,
            "binary_skipped": [
                {"commit": commit, "path": _display(path), "rules": list(rules)}
                for commit, entries in events.binary.items()
                for path, rules in entries
            ],
        },
        "timestamps": _timestamps(result),
        "review": {
            "flagged": [
                {
                    "commit": flag.oid,
                    "reviewed": flag.reviewed,
                    "mentions": [_display(name) for name in flag.mentions],
                }
                for flag in result.flags
            ],
            "overridden": events.overridden,
            "stale_overrides": result.stale_overrides,
        },
        "trufflehog": {
            "findings": result.ingestion.findings,
            "warnings": list(result.ingestion.warnings),
        },
        "verification": {
            "passed": not result.violations,
            "violations": [{"check": v.check, "detail": v.detail} for v in result.violations],
        },
    }


def write(result: RewriteResult, path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(to_dict(result), f, indent=2)
        f.write("\n")


def summary(result: RewriteResult) -> str:
    history = result.history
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
            lines.append(f"  {_display(path)} (by {reason}, {count} commit(s))")
    lines.extend(_scrub_summary(result))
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
        lines.extend(f"  {warning}" for warning in result.ingestion.warnings)
    if result.violations:
        lines.append(f"Verification: failed with {len(result.violations)} violation(s)")
        lines.extend(f"  {violation}" for violation in result.violations)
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
        lines.extend(f"  {_display(path)}" for path in binary)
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
            tags.append({"tag": tag.name, "tagger": _change(tag.tagger, stamp)})
    return {"commits": commits, "tags": tags}


def _change(ident: Ident, stamp: Stamp) -> dict[str, str]:
    before = Stamp(ident.timestamp, ident.offset)
    return {"from": _raw(before), "to": _raw(stamp)}


def _raw(stamp: Stamp) -> str:
    return stamp.encode().decode(errors="backslashreplace")
