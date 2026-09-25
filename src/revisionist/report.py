import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from revisionist.engine import RewriteResult


def _display(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")


def to_dict(result: RewriteResult) -> dict[str, Any]:
    history = result.history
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
    if result.violations:
        lines.append(f"Verification: failed with {len(result.violations)} violation(s)")
        lines.extend(f"  {violation}" for violation in result.violations)
    else:
        lines.append("Verification: passed")
    return "\n".join(lines)
