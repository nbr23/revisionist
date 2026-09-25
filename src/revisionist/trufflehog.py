import json
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from revisionist.config import Config, TrufflehogConfig
from revisionist.errors import RevisionistError
from revisionist.history import History
from revisionist.scrub import Rule, RuleSet, literal_rule, redact


class TrufflehogError(RevisionistError):
    pass


@dataclass(frozen=True)
class Finding:
    detector: str
    verified: bool
    decoder: str
    values: tuple[bytes, ...] = field(repr=False)
    composite: bool
    commit: str | None
    file: str | None

    def location(self) -> str:
        where = self.file or "unknown file"
        return f"{where} (commit {self.commit[:12]})" if self.commit else where


@dataclass(frozen=True)
class Ingestion:
    rules: RuleSet
    findings: int
    warnings: tuple[str, ...]


def parse(text: bytes, origin: str) -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as e:
            raise TrufflehogError(f"{origin}:{number}: not valid JSON ({e.msg})") from None
        if not isinstance(record, dict):
            raise TrufflehogError(f"{origin}:{number}: expected a JSON object")
        findings.append(_finding(record))
    return findings


def _finding(record: dict[str, Any]) -> Finding:
    raw = record.get("Raw") or ""
    raw_v2 = record.get("RawV2") or ""
    parts = record.get("SecretParts") or {}
    values = [raw, raw_v2, *(v for v in parts.values() if isinstance(v, str))]
    git_meta = ((record.get("SourceMetadata") or {}).get("Data") or {}).get("Git") or {}
    return Finding(
        detector=str(record.get("DetectorName") or "unknown"),
        verified=bool(record.get("Verified")),
        decoder=str(record.get("DecoderName") or "PLAIN"),
        values=tuple(dict.fromkeys(v.encode() for v in values if v)),
        composite=bool(raw_v2) and raw_v2 != raw and not parts,
        commit=git_meta.get("commit"),
        file=git_meta.get("file"),
    )


def scan(repo: Path, branch: str, settings: TrufflehogConfig) -> list[Finding]:
    binary = shutil.which(settings.binary)
    if binary is None:
        raise TrufflehogError(f"trufflehog binary {settings.binary!r} not found")
    args = [
        binary,
        "git",
        repo.resolve().as_uri(),
        f"--branch={branch}",
        "--bare",
        "--json",
        "--no-update",
        "--fail-on-scan-errors",
        "--log-level=-1",
    ]
    if not settings.verified_only:
        args.append("--no-verification")
    proc = subprocess.run(args, capture_output=True, check=False)
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip().splitlines()[-3:]
        raise TrufflehogError(f"trufflehog exited with {proc.returncode}: {' | '.join(tail)}")
    return parse(proc.stdout, "trufflehog output")


def ingest(config: Config, history: History) -> Ingestion:
    settings = config.trufflehog
    base = config.scrub.rules
    if not settings.enabled:
        return Ingestion(base, 0, ())
    findings: list[Finding] = []
    if settings.report:
        try:
            findings += parse(settings.report.read_bytes(), settings.report.name)
        except FileNotFoundError:
            raise TrufflehogError(f"trufflehog report not found: {settings.report}") from None
    if settings.run:
        findings += scan(history.repo, history.branch, settings)
    if settings.verified_only:
        findings = [f for f in findings if f.verified]
    rules, warnings = _rules(findings, config.scrub.replacement, settings.min_length)
    ruleset = RuleSet((*base.rules, *rules))
    composite = [f for f in findings if f.composite]
    if composite and not settings.allow_composite:
        raise TrufflehogError(_composite_failure(composite, ruleset))
    return Ingestion(ruleset, len(findings), tuple(warnings))


def _composite_failure(findings: Iterable[Finding], rules: RuleSet) -> str:
    locations = sorted(
        {redact(f"  {f.detector} finding in {f.location()}", rules) for f in findings}
    )
    return "\n".join(
        [
            "trufflehog findings have a composite value and no SecretParts, so parts of the",
            "secret cannot be turned into rules and could leak undetected. Use a trufflehog",
            "version that reports SecretParts, add explicit rules for every part and set",
            "trufflehog.allow_composite = true, or exclude the files:",
            *locations,
        ]
    )


def _rules(
    findings: Iterable[Finding], replacement: bytes, min_length: int
) -> tuple[list[Rule], list[str]]:
    values: dict[bytes, str] = {}
    warnings = []
    for finding in findings:
        if finding.composite:
            warnings.append(
                f"{finding.detector} finding in {finding.location()} has a composite value and no "
                "SecretParts; parts of it may not be scrubbed (upgrade trufflehog or add a rule)"
            )
        if finding.decoder != "PLAIN":
            warnings.append(
                f"{finding.detector} finding in {finding.location()} was decoded from "
                f"{finding.decoder}; the encoded text is not scrubbed (add a rule or exclude it)"
            )
        for value in finding.values:
            if len(value) < min_length:
                warnings.append(
                    f"{finding.detector} finding in {finding.location()} has a part shorter than "
                    f"{min_length} characters; it was not turned into a rule"
                )
            else:
                values.setdefault(value, finding.detector)
    rules = []
    counters: dict[str, int] = {}
    for value, detector in sorted(values.items(), key=lambda item: (item[1], item[0])):
        counters[detector] = counters.get(detector, 0) + 1
        rule_id = f"trufflehog:{detector}:{counters[detector]}"
        rules.append(literal_rule(rule_id, value, replacement))
    return rules, list(dict.fromkeys(warnings))
