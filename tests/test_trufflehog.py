import json
import random
import shutil
import string
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from builder import RepoBuilder, digest

from revisionist import engine, history, report
from revisionist.cli import main
from revisionist.config import Config, ConfigError, load
from revisionist.engine import VerificationFailed
from revisionist.gitio import all_objects
from revisionist.trufflehog import TrufflehogError, ingest, parse

type WriteConfig = Callable[..., Config]

requires_binary = pytest.mark.skipif(
    shutil.which("trufflehog") is None, reason="trufflehog binary not installed"
)


@dataclass(frozen=True)
class Credentials:
    github: str
    aws_id: str
    aws_secret: str


def fake_credentials(seed: int) -> Credentials:
    rng = random.Random(seed)
    alnum = string.ascii_letters + string.digits

    def pick(alphabet: str, size: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(size))

    return Credentials(
        github="ghp_" + pick(alnum, 36),
        aws_id="AKIA" + pick(string.ascii_uppercase + "234567", 16),
        aws_secret=pick(alnum + "+/", 40),
    )


CREDS = fake_credentials(7)


def record(
    detector: str,
    raw: str,
    raw_v2: str = "",
    parts: dict[str, str] | None = None,
    verified: bool = False,
    decoder: str = "PLAIN",
    file: str = "config.env",
) -> dict:
    return {
        "SourceMetadata": {
            "Data": {"Git": {"commit": "a" * 40, "file": file, "line": 1, "email": "t <t@x>"}}
        },
        "SourceID": 1,
        "SourceType": 16,
        "SourceName": "trufflehog - git",
        "DetectorType": 2,
        "DetectorName": detector,
        "DecoderName": decoder,
        "Verified": verified,
        "Raw": raw,
        "RawV2": raw_v2,
        "Redacted": raw,
        "ExtraData": {},
        "StructuredData": None,
        **({"SecretParts": parts} if parts is not None else {}),
    }


def aws_record(**overrides: object) -> dict:
    return record(
        "AWS",
        CREDS.aws_id,
        f"{CREDS.aws_id}:{CREDS.aws_secret}",
        {"access_key_id": CREDS.aws_id, "secret_access_key": CREDS.aws_secret},
        **overrides,
    )


def jsonl(*records: dict) -> bytes:
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


def test_parse_real_output_shape() -> None:
    findings = parse(jsonl(aws_record(), record("Github", CREDS.github)) + b"\n", "report")
    aws, github = findings
    assert (aws.detector, aws.verified, aws.decoder, aws.composite) == (
        "AWS",
        False,
        "PLAIN",
        False,
    )
    assert aws.values == (
        CREDS.aws_id.encode(),
        f"{CREDS.aws_id}:{CREDS.aws_secret}".encode(),
        CREDS.aws_secret.encode(),
    )
    assert (aws.commit, aws.file) == ("a" * 40, "config.env")
    assert github.values == (CREDS.github.encode(),)
    assert CREDS.aws_secret not in repr(aws)


def test_parse_flags_composite_values_without_parts() -> None:
    legacy = record("AWS", CREDS.aws_id, f"{CREDS.aws_id}:{CREDS.aws_secret}")
    assert parse(jsonl(legacy), "report")[0].composite


@pytest.mark.parametrize(
    ("text", "message"),
    [(b'{"Raw": "x"}\nnot json\n', r"report:2: not valid JSON"), (b"[1]\n", "report:1: expected")],
)
def test_parse_errors(text: bytes, message: str) -> None:
    with pytest.raises(TrufflehogError, match=message):
        parse(text, "report")


def trufflehog_config(tmp_path: Path, section: str) -> Config:
    path = tmp_path / "revisionist.toml"
    path.write_text(f'[source]\nrepo = "s"\n[output]\nrepo = "o"\n[trufflehog]\n{section}')
    return load(path)


def ingest_report(tmp_path: Path, *records: dict, section: str = ""):
    (tmp_path / "th.jsonl").write_bytes(jsonl(*records))
    config = trufflehog_config(tmp_path, f'report = "th.jsonl"\n{section}')
    return ingest(config, None)


def test_ingest_builds_sorted_deduplicated_rules(tmp_path: Path) -> None:
    other = fake_credentials(8)
    result = ingest_report(
        tmp_path,
        record("Github", other.github),
        aws_record(),
        record("Github", CREDS.github),
        record("Github", CREDS.github, file="copy.env"),
    )
    assert result.findings == 4
    rules = {rule.id: rule.pattern for rule in result.rules.rules}
    assert set(rules) == {
        "trufflehog:AWS:1",
        "trufflehog:AWS:2",
        "trufflehog:AWS:3",
        "trufflehog:Github:1",
        "trufflehog:Github:2",
    }
    assert sorted(rules.values()) == sorted(
        v.encode()
        for v in (
            other.github,
            CREDS.github,
            CREDS.aws_id,
            CREDS.aws_secret,
            f"{CREDS.aws_id}:{CREDS.aws_secret}",
        )
    )
    assert {r.replacement for r in result.rules.rules} == {b"***REMOVED***"}
    assert result.warnings == ()


def test_ingest_warnings_never_contain_values(tmp_path: Path) -> None:
    result = ingest_report(
        tmp_path,
        record("AWS", CREDS.aws_id, f"{CREDS.aws_id}:{CREDS.aws_secret}"),
        record("Github", CREDS.github, decoder="BASE64", file="blob.b64"),
        record(
            "URI", "https://admin:pw@db.internal", parts={"username": "admin", "password": "pw"}
        ),
        section="allow_composite = true\n",
    )
    text = "\n".join(result.warnings)
    assert "AWS finding in config.env (commit aaaaaaaaaaaa) has a composite value" in text
    assert "Github finding in blob.b64 (commit aaaaaaaaaaaa) was decoded from BASE64" in text
    assert "URI finding in config.env (commit aaaaaaaaaaaa) has a part shorter than 8" in text
    for value in (CREDS.aws_id, CREDS.aws_secret, CREDS.github, "admin", "pw"):
        assert value not in text
    assert b"admin" not in {rule.pattern for rule in result.rules.rules}


def test_composite_findings_fail_by_default(tmp_path: Path) -> None:
    legacy = record("AWS", CREDS.aws_id, f"{CREDS.aws_id}:{CREDS.aws_secret}")
    with pytest.raises(TrufflehogError) as raised:
        ingest_report(tmp_path, legacy, record("Github", CREDS.github))
    message = str(raised.value)
    assert "AWS finding in config.env (commit aaaaaaaaaaaa)" in message
    assert "allow_composite" in message
    for value in (CREDS.aws_id, CREDS.aws_secret, CREDS.github):
        assert value not in message


def test_verified_only_and_min_length(tmp_path: Path) -> None:
    result = ingest_report(
        tmp_path,
        record("Github", CREDS.github, verified=True),
        aws_record(),
        section="verified_only = true\nmin_length = 50\n",
    )
    assert result.findings == 1
    assert result.rules.rules == ()
    assert len(result.warnings) == 1


def test_ingest_keeps_configured_rules(tmp_path: Path) -> None:
    path = tmp_path / "revisionist.toml"
    (tmp_path / "th.jsonl").write_bytes(jsonl(record("Github", CREDS.github)))
    path.write_text(
        '[source]\nrepo = "s"\n[output]\nrepo = "o"\n'
        '[scrub]\nreplacement = "<x>"\n[[scrub.rules]]\nid = "mine"\nliteral = "hostname"\n'
        '[trufflehog]\nreport = "th.jsonl"\n'
    )
    rules = ingest(load(path), None).rules.rules
    assert [(r.id, r.replacement) for r in rules] == [
        ("mine", b"<x>"),
        ("trufflehog:Github:1", b"<x>"),
    ]


def test_trufflehog_config(tmp_path: Path) -> None:
    config = trufflehog_config(
        tmp_path,
        'report = "r.jsonl"\nrun = true\nverified_only = true\nrescan = false\n'
        'binary = "/opt/th"\nmin_length = 12\nallow_composite = true\n',
    )
    th = config.trufflehog
    assert (
        th.enabled,
        th.report,
        th.run,
        th.verified_only,
        th.rescan,
        th.binary,
        th.min_length,
        th.allow_composite,
    ) == (True, tmp_path / "r.jsonl", True, True, False, "/opt/th", 12, True)
    defaults = trufflehog_config(tmp_path, "").trufflehog
    assert (defaults.enabled, defaults.report, defaults.run, defaults.rescan) == (
        True,
        None,
        False,
        True,
    )


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ("colour = 1\n", "trufflehog.colour"),
        ("min_length = 0\n", "at least 1"),
        ("run = 1\n", "trufflehog.run must be of type bool"),
    ],
)
def test_invalid_trufflehog_config(tmp_path: Path, section: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        trufflehog_config(tmp_path, section)


def test_reserved_rule_ids(tmp_path: Path) -> None:
    path = tmp_path / "revisionist.toml"
    path.write_text(
        '[source]\nrepo = "s"\n[output]\nrepo = "o"\n'
        '[[scrub.rules]]\nid = "trufflehog:AWS:1"\nliteral = "x"\n'
    )
    with pytest.raises(ConfigError, match="reserved"):
        load(path)


def test_missing_report_and_binary(tmp_path: Path, source: RepoBuilder) -> None:
    with pytest.raises(TrufflehogError, match="report not found"):
        ingest(trufflehog_config(tmp_path, 'report = "missing.jsonl"\n'), None)
    source.commit({"a.txt": "a\n"})
    config = trufflehog_config(tmp_path, 'run = true\nbinary = "no-such-trufflehog-binary"\n')
    with pytest.raises(TrufflehogError, match="not found"):
        ingest(config, history.read(source.path, "main"))


def leaky_repo(repo: RepoBuilder) -> None:
    repo.commit({"README.md": "service\n"}, message="init\n")
    repo.commit(
        {
            "config.env": (
                f"GITHUB_TOKEN={CREDS.github}\n"
                f"aws_access_key_id = {CREDS.aws_id}\n"
                f"aws_secret_access_key = {CREDS.aws_secret}\n"
            )
        },
        message="add config\n",
    )
    repo.commit({"config.env": None, "app.py": "import os\n"}, message="remove config\n")


def leaks(repo: Path) -> list[str]:
    needles = [v.encode() for v in (CREDS.github, CREDS.aws_id, CREDS.aws_secret)]
    return [oid for oid, _, data in all_objects(repo) if any(n in data for n in needles)]


@requires_binary
def test_run_mode_scrubs_everything_trufflehog_finds(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    leaky_repo(source)
    before = digest(source.path)
    config = write_config(source.path, body="[trufflehog]\nrun = true\n")

    result = engine.rewrite(config)

    assert result.ingestion.findings >= 2
    assert {r.split(":")[1] for r in result.events.hits} >= {"AWS", "Github"}
    assert leaks(config.output.repo) == []
    assert digest(source.path) == before


@requires_binary
def test_report_mode_with_real_report(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    leaky_repo(source)
    report = tmp_path / "trufflehog.jsonl"
    output = subprocess.run(
        [
            "trufflehog",
            "git",
            source.path.as_uri(),
            "--branch=main",
            "--bare",
            "--json",
            "--no-verification",
            "--no-update",
            "--log-level=-1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    report.write_bytes(output)
    config = write_config(source.path, body=f'[trufflehog]\nreport = "{report}"\n')
    engine.rewrite(config)
    assert leaks(config.output.repo) == []


@requires_binary
def test_rescan_catches_what_rules_missed(source: RepoBuilder, write_config: WriteConfig) -> None:
    leaky_repo(source)
    config = write_config(source.path, body="[trufflehog]\nrescan = true\n")
    with pytest.raises(VerificationFailed) as raised:
        engine.rewrite(config)
    details = [v.detail for v in raised.value.result.violations if v.check == "trufflehog"]
    assert any(d.startswith("Github finding in config.env") for d in details)
    assert all(CREDS.github not in d and CREDS.aws_secret not in d for d in details)
    assert not config.output.repo.exists()


@requires_binary
def test_bare_source_run_mode(
    make_repo: Callable[..., RepoBuilder], write_config: WriteConfig
) -> None:
    repo = make_repo(bare=True)
    leaky_repo(repo)
    config = write_config(repo.path, body="[trufflehog]\nrun = true\n")
    engine.rewrite(config)
    assert leaks(config.output.repo) == []


@requires_binary
def test_legacy_report_without_parts_fails_unless_allowed(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    leaky_repo(source)
    output = subprocess.run(
        [
            "trufflehog",
            "git",
            source.path.as_uri(),
            "--branch=main",
            "--bare",
            "--json",
            "--no-verification",
            "--no-update",
            "--log-level=-1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    legacy = []
    for line in output.splitlines():
        entry = json.loads(line)
        entry.pop("SecretParts", None)
        legacy.append(entry)
    report_path = tmp_path / "legacy.jsonl"
    report_path.write_bytes(jsonl(*legacy))
    strict = write_config(source.path, body=f'[trufflehog]\nreport = "{report_path}"\n')
    with pytest.raises(TrufflehogError, match="composite value and no SecretParts"):
        engine.rewrite(strict)
    assert not strict.output.repo.exists()

    body = f'[trufflehog]\nreport = "{report_path}"\nallow_composite = true\n'
    config = write_config(source.path, body=body)
    result = engine.rewrite(config)

    summary = report.summary(result)
    assert "AWS finding in config.env" in summary
    assert "has a composite value and no SecretParts" in summary
    assert CREDS.aws_secret not in summary


@requires_binary
def test_cli_verify_runs_trufflehog(
    source: RepoBuilder, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    leaky_repo(source)
    config = write_config(source.path, body="[trufflehog]\nrun = true\n")
    assert main(["rewrite", "--config", str(config.path)]) == 0
    assert "TruffleHog findings: " in capsys.readouterr().out
    assert main(["verify", "--config", str(config.path)]) == 0
    assert capsys.readouterr().out == "Verification passed\n"
