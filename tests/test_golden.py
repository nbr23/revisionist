import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from revisionist.fakerepo import explore, oracle
from revisionist.fakerepo import manifest as manifest_module
from revisionist.fakerepo.builder import digest
from revisionist.fakerepo.generator import PRESETS, generate
from revisionist.fakerepo.manifest import Manifest
from revisionist.gitio import git

GOLDEN = Path(__file__).with_name("golden")
# Canaries: changing either is a deliberate act, with its reason given in the commit message.
GOLDEN_SOURCE_TIP = "d56db14b127053ba69342831aeade5fe8853a5ea"
GOLDEN_OUTPUT_TIP = "0eb0a7fed9ca502aee8a4c8e3fcdd60f6d049caa"

DROPPED = {
    ".cursor/rules/style.mdc": ("pattern", 2),
    "AGENTS.md": ("pattern", 1),
    "CLAUDE.md": ("pattern", 8),
    "TODO.md": ("pattern", 3),
    "docs/internal/roadmap.md": ("pattern", 2),
    "docs/plan.md": ("content", 1),
    "ideas.md": ("content", 1),
    "notes/.gitkeep": ("pattern", 1),
    "notes/diagram.png": ("pattern", 1),
    "notes/ideas.md": ("pattern", 3),
    "notes/meeting-24.md": ("pattern", 2),
    "notes/r\\xe9union.md": ("pattern", 1),
    "notes/host.example.md": ("pattern", 1),
    "src/CLAUDE.md": ("pattern", 2),
}
PLAN_HITS = {
    "db-password": 5,
    "internal-host": 1,
    "rules.txt:1": 2,
    "rules.txt:2": 11,
    "trufflehog:AWS:1": 1,
    "trufflehog:AWS:3": 1,
    "trufflehog:Github:1": 2,
    "trufflehog:Github:2": 2,
}


@dataclass(frozen=True)
class Golden:
    root: Path
    source: Path
    manifest: Manifest
    manifest_path: Path
    digest: str


@dataclass(frozen=True)
class Workflow:
    results: dict[str, CompletedProcess[bytes]]
    plan: dict
    rewrite: dict
    output: Path
    secrets: Path


def configure(golden: Golden, name: str, source: Path, overrides: Path | None = None) -> Path:
    secrets = golden.root / f"{name}-secrets"
    secrets.mkdir()
    for file in ("rules.txt", "mailmap"):
        shutil.copy(GOLDEN / file, secrets / file)
    if overrides:
        shutil.copy(overrides, secrets / "messages.json")
    text = (GOLDEN / "revisionist.toml").read_text()
    for placeholder, value in (
        ("@SOURCE@", source),
        ("@OUTPUT@", golden.root / name),
        ("@SECRETS@", secrets),
    ):
        text = text.replace(placeholder, str(value))
    (secrets / "revisionist.toml").write_text(text)
    return secrets / "revisionist.toml"


@pytest.fixture(scope="module")
def golden(tmp_path_factory: pytest.TempPathFactory) -> Golden:
    root = tmp_path_factory.mktemp("golden")
    seed, settings = PRESETS["golden"]
    manifest = generate(seed, settings, root / "source")
    manifest_module.dump(manifest, root / "manifest.json")
    return Golden(root, root / "source", manifest, root / "manifest.json", digest(root / "source"))


@pytest.fixture(scope="module")
def workflow(golden: Golden) -> Workflow:
    if shutil.which("trufflehog") is None:
        pytest.skip("trufflehog binary not installed")
    config = configure(golden, "out", golden.source)
    secrets = config.parent
    results = {
        "plan": explore.revisionist("plan", "--config", config, "--report", secrets / "plan.json"),
        "review": explore.revisionist("review", "--config", config, manifest=golden.manifest_path),
        "rewrite": explore.revisionist(
            "rewrite", "--config", config, "--report", secrets / "rewrite.json"
        ),
        "verify": explore.revisionist("verify", "--config", config),
    }
    for name, proc in results.items():
        assert proc.returncode == 0, (name, proc.stdout.decode(), proc.stderr.decode())
    return Workflow(
        results,
        json.loads((secrets / "plan.json").read_text()),
        json.loads((secrets / "rewrite.json").read_text()),
        golden.root / "out",
        secrets,
    )


def tip(repo: Path) -> str:
    return git("rev-parse", "refs/heads/main", cwd=repo).decode().strip()


def test_source_canary(golden: Golden) -> None:
    assert golden.manifest.source_tip == GOLDEN_SOURCE_TIP


def test_references_are_planted(golden: Golden) -> None:
    reviewed = {mention.commit for mention in golden.manifest.mentions}
    assert [
        (r.object, r.number, len(r.text), r.target_number, r.kept, r.source in reviewed)
        for r in golden.manifest.references
    ] == [
        ("commit", 45, 12, 38, False, False),
        ("commit", 51, 7, 1, True, True),
        ("commit", 58, 40, 34, True, False),
        ("commit", 59, 8, 32, True, False),
        ("tag", None, 12, 20, True, False),
    ]


def test_plan_drops(workflow: Workflow) -> None:
    found: dict[str, tuple[str, int]] = {}
    for entry in workflow.plan["dropped_paths"]:
        reason, count = found.get(entry["path"], (entry["reason"], 0))
        assert reason == entry["reason"]
        found[entry["path"]] = (reason, count + 1)
    assert found == DROPPED
    assert workflow.plan["commits"] == {"total": 80, "kept": 70, "pruned": 10}


def test_plan_scrub_hits(workflow: Workflow) -> None:
    assert workflow.plan["scrub"]["hits"] == PLAN_HITS
    assert workflow.plan["scrub"]["binary_skipped"] == []


def test_plan_flags_every_mention(golden: Golden, workflow: Workflow) -> None:
    flagged = workflow.plan["review"]["flagged"]
    assert len(flagged) == 26
    mentioned = {f["commit"]: f["mentions"] for f in flagged if f["mentions"]}
    assert mentioned == {m.commit: [m.name.decode()] for m in golden.manifest.mentions}
    assert [bool(f["mentions"]) for f in flagged[: len(mentioned)]] == [True] * len(mentioned)
    assert "3 message(s) changed" in workflow.results["review"].stdout.decode()


def test_plan_redates_every_violation(golden: Golden, workflow: Workflow) -> None:
    timestamps = workflow.plan["timestamps"]
    assert (len(timestamps["commits"]), len(timestamps["tags"])) == (58, 1)
    changes = {c["commit"]: c for c in timestamps["commits"]}
    tags = {t["tag"]: t for t in timestamps["tags"]}
    kept = {old for old, new in workflow.plan["commit_map"].items() if new}
    for violation in golden.manifest.violations:
        if violation.object == "commit" and violation.id not in kept:
            continue
        change = (changes if violation.object == "commit" else tags)[violation.id][violation.role]
        assert change["from"] == violation.date
        assert change["to"].split()[0] != violation.date.split()[0]


def test_trufflehog_findings_match_the_manifest(golden: Golden, workflow: Workflow) -> None:
    visible = [
        location
        for secret in golden.manifest.secrets
        if secret.kind in ("github", "aws")
        for location in secret.locations
        if location.object in ("blob", "commit")
    ]
    assert workflow.plan["trufflehog"] == {"findings": len(visible), "warnings": []}
    detectors = {rule.split(":")[1] for rule in PLAN_HITS if rule.startswith("trufflehog:")}
    assert detectors == {"AWS", "Github"}


def test_rewrite_applies_the_review(workflow: Workflow) -> None:
    review = workflow.rewrite["review"]
    assert len(review["overridden"]) == 3
    assert all(f["reviewed"] for f in review["flagged"])
    # The reviewed messages were shown already scrubbed, so the override that replaced the one
    # message carrying an internal host name leaves that rule nothing to match.
    expected = {rule: hits for rule, hits in PLAN_HITS.items() if rule != "internal-host"}
    assert workflow.rewrite["scrub"]["hits"] == expected


def test_reports_hold_no_planted_secret(golden: Golden, workflow: Workflow) -> None:
    values = [value for secret in golden.manifest.secrets for value in secret.values]
    texts = [(workflow.secrets / name).read_bytes() for name in ("plan.json", "rewrite.json")]
    texts += [proc.stdout + proc.stderr for proc in workflow.results.values()]
    assert not any(value in text for value in values for text in texts)


def test_oracle_passes(golden: Golden, workflow: Workflow) -> None:
    assert oracle.check(workflow.output, golden.manifest, reviewed=True) == []


def test_output_canary(workflow: Workflow) -> None:
    assert tip(workflow.output) == GOLDEN_OUTPUT_TIP


def test_reruns_are_deterministic_and_idempotent(golden: Golden, workflow: Workflow) -> None:
    overrides = workflow.secrets / "messages.json"
    for name, source in (("again", golden.source), ("twice", workflow.output)):
        config = configure(golden, name, source, overrides)
        proc = explore.revisionist("rewrite", "--config", config)
        assert proc.returncode == 0, proc.stderr.decode()
        assert oracle.same_refs(workflow.output, golden.root / name), name


def test_source_is_untouched(golden: Golden, workflow: Workflow) -> None:
    assert digest(golden.source) == golden.digest
