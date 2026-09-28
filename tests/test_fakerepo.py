import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from revisionist import policy as policy_module
from revisionist.config import TrufflehogConfig
from revisionist.fakerepo import manifest as manifest_module
from revisionist.fakerepo.cli import apply_settings, fakerepo
from revisionist.fakerepo.generator import FakeRepoError, generate
from revisionist.fakerepo.manifest import Manifest, Settings
from revisionist.gitio import (
    EMPTY_BLOB,
    CatFile,
    git,
    parse_commit,
    parse_tag,
    tree_entries,
)
from revisionist.trufflehog import scan

FAKEREPO = Path(sys.executable).with_name("revisionist-fakerepo")
SCENARIOS = {
    "default": (1985, Settings()),
    "inside": (
        7,
        Settings(
            commits=40, branches=2, identities=2, mode="inside", zone="America/New_York", days=120
        ),
    ),
}
SMALL = Settings(
    commits=16, branches=0, tags=0, binaries=0, odd_names=False, identities=0, secret_density=0
)

requires_binary = pytest.mark.skipif(
    shutil.which("trufflehog") is None, reason="trufflehog binary not installed"
)


@pytest.fixture(scope="module", params=sorted(SCENARIOS))
def generated(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    seed, settings = SCENARIOS[request.param]
    repo = tmp_path_factory.mktemp(request.param) / "repo"
    return repo, generate(seed, settings, repo)


def refs(repo: Path) -> str:
    return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()


def commits(repo: Path) -> dict[str, object]:
    order = git("rev-list", "--topo-order", "--reverse", "main", cwd=repo).decode().split()
    with CatFile(repo) as cat:
        return {oid: parse_commit(cat.read(oid)[1]) for oid in order}


def tree(repo: Path, commit: str) -> dict[bytes, str]:
    return {path: blob for _, blob, path in tree_entries(repo, commit)}


def annotated(repo: Path, name: str):
    oid = git("rev-parse", f"refs/tags/{name}", cwd=repo).decode().strip()
    return parse_tag(git("cat-file", "tag", oid, cwd=repo))


def test_same_seed_gives_the_same_repository(tmp_path: Path) -> None:
    first = generate(3, SMALL, tmp_path / "a")
    second = generate(3, SMALL, tmp_path / "b")
    assert manifest_module.dumps(first) == manifest_module.dumps(second)
    assert refs(tmp_path / "a") == refs(tmp_path / "b")
    assert generate(4, SMALL, tmp_path / "c").source_tip != first.source_tip


def test_cli_is_deterministic_across_processes(tmp_path: Path) -> None:
    for name, hash_seed in (("a", "1"), ("b", "2")):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        proc = subprocess.run(
            [FAKEREPO, "--preset", "golden", "--out", tmp_path / name]
            + ["--manifest", tmp_path / f"{name}.json"],
            capture_output=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode()
    assert (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes()
    assert refs(tmp_path / "a") == refs(tmp_path / "b")


def test_small_settings(tmp_path: Path) -> None:
    manifest = generate(1, SMALL, tmp_path / "repo")
    assert not manifest.secrets and not manifest.identities
    assert not manifest.structure.merges and not manifest.structure.tags
    assert manifest.dropped


def test_a_skipped_day_gets_no_commits(tmp_path: Path) -> None:
    skipped = Settings(zone="Pacific/Apia", start="2011-12-15", days=40, commits=80, mode="inside")
    manifest = generate(4012, skipped, tmp_path / "repo")
    p = manifest.policy
    policy = policy_module.build(p.zone, p.mode, p.business_days, p.business_hours, p.active_hours)
    days = {
        policy.local_date(raw.committer.timestamp) for raw in commits(tmp_path / "repo").values()
    }
    assert date(2011, 12, 30) not in days
    assert "2011-12-30" not in manifest.structure.dst_days


def test_manifest_round_trip(generated: tuple[Path, Manifest]) -> None:
    _, manifest = generated
    assert manifest_module.loads(manifest_module.dumps(manifest)) == manifest


def test_manifest_rejects_other_versions() -> None:
    with pytest.raises(manifest_module.ManifestError, match="version 2"):
        manifest_module.loads('{"version": 1}')


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"commits": -1}, "commits must be a non-negative integer"),
        ({"secret_density": 1.5}, "secret_density must be between 0 and 1"),
        ({"branches": 99}, "branches must be at most"),
        ({"days": 0}, "days must be at least 1"),
        ({"start": "soon"}, "is not an ISO date"),
        ({"zone": "Mars/Olympus"}, "Mars/Olympus"),
        ({"mode": "sideways"}, "time.mode must be one of"),
        ({"commits": 10}, "these settings need at least"),
    ],
)
def test_invalid_settings(tmp_path: Path, changes: dict, message: str) -> None:
    with pytest.raises(FakeRepoError, match=message):
        generate(1, Settings(**changes), tmp_path / "repo")


def test_refuses_a_non_empty_output(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "file").write_text("x")
    with pytest.raises(FakeRepoError, match="must not exist or must be empty"):
        generate(1, SMALL, tmp_path / "repo")


def test_apply_settings() -> None:
    settings = apply_settings(
        Settings(),
        ["commits=30", "odd_names=false", "secret_density=0.5", "active_hours=06:00-22:00"],
    )
    assert (settings.commits, settings.odd_names, settings.secret_density) == (30, False, 0.5)
    assert settings.active_hours == ("06:00", "22:00")
    for bad in ("nope=1", "commits", "commits=many", "odd_names=yes", "active_hours=06:00"):
        with pytest.raises(FakeRepoError):
            apply_settings(Settings(), [bad])


def test_cli_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "repo"
    assert fakerepo(["--out", str(out), "--manifest", str(out / "m.json"), "--seed", "1"]) == 2
    assert fakerepo(["--out", str(out), "--manifest", str(tmp_path / "m.json")]) == 2
    err = capsys.readouterr().err
    assert "must not be inside" in err and "--seed is required" in err


def test_secret_locations(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    kinds = {secret.kind for secret in manifest.secrets}
    assert kinds == {"github", "aws", "literal", "regex"}
    objects = {loc.object for secret in manifest.secrets for loc in secret.locations}
    assert {"blob", "commit", "tag"} <= objects
    for secret in manifest.secrets:
        for loc in secret.locations:
            assert loc.commit
            match loc.object:
                case "blob":
                    assert loc.path
                    data = git("cat-file", "blob", loc.commit.encode() + b":" + loc.path, cwd=repo)
                case "commit":
                    data = parse_commit(git("cat-file", "commit", loc.commit, cwd=repo)).message
                case "tag":
                    assert loc.tag
                    data = annotated(repo, loc.tag).message
                case _:
                    assert loc.path in tree(repo, loc.commit)
                    data = loc.path
            assert all(value in data for value in secret.values), (secret.id, loc)


def test_planted_values_appear_nowhere_else(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    for secret in manifest.secrets:
        located = {loc.commit for loc in secret.locations if loc.object in ("commit", "tag")}
        for oid, raw in commits(repo).items():
            if any(value in raw.message for value in secret.values):
                assert oid in located, (secret.id, oid)


def test_dropped_paths(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    history = commits(repo)
    trees = {oid: tree(repo, oid) for oid in history}
    by_path = {d.path: d for d in manifest.dropped}
    assert {d.category for d in manifest.dropped} >= {
        "agent-notes",
        "todo",
        "notes",
        "internal",
        "copy",
        "rename",
    }
    for entry in manifest.dropped:
        changed = [
            oid
            for oid, raw in history.items()
            if entry.path in trees[oid]
            and trees[oid][entry.path]
            != (trees[raw.parents[0]].get(entry.path) if raw.parents else None)
        ]
        assert list(entry.commits) == changed, entry.path
        seen = {trees[oid][entry.path] for oid in history if entry.path in trees[oid]}
        assert set(entry.blobs) == seen - {EMPTY_BLOB}
        if entry.origin:
            assert set(entry.blobs) <= set(by_path[entry.origin].blobs)
    blobs = manifest.dropped_blobs
    for oid, entries in trees.items():
        for path, blob in entries.items():
            assert path in by_path or blob not in blobs, (oid, path)


def test_time_violations(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    p = manifest.policy
    policy = policy_module.build(p.zone, p.mode, p.business_days, p.business_hours, p.active_hours)
    history = commits(repo)
    expected = []
    stamps = []
    for oid, raw in history.items():
        for role, ident in (("author", raw.author), ("committer", raw.committer)):
            stamps.append(ident.timestamp)
            if not policy.is_allowed(ident.timestamp):
                expected.append(("commit", oid, role))
    for info in manifest.structure.tags:
        if info.annotated:
            tagger = annotated(repo, info.name).tagger
            assert tagger
            stamps.append(tagger.timestamp)
            if not policy.is_allowed(tagger.timestamp):
                expected.append(("tag", info.name, "tagger"))
    assert [(v.object, v.id, v.role) for v in manifest.violations] == expected
    assert manifest.cap == max(stamps)
    ratio = sum(1 for v in manifest.violations if v.role == "committer") / len(history)
    assert abs(ratio - manifest.settings.violation_ratio) < 0.25
    local_days = {
        policy.local_date(raw.committer.timestamp).isoformat() for raw in history.values()
    }
    assert set(manifest.structure.dst_days) <= local_days


def test_identities(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    history = commits(repo)
    idents = [(r.author.name, r.author.email) for r in history.values()]
    idents += [(r.committer.name, r.committer.email) for r in history.values()]
    for info in manifest.structure.tags:
        if info.annotated:
            tagger = annotated(repo, info.name).tagger
            assert tagger
            idents.append((tagger.name, tagger.email))
    assert len(manifest.identities) >= manifest.settings.identities
    for entry in manifest.identities:
        assert idents.count((entry.old.name, entry.old.email)) == entry.count
        assert entry.old.email.lower() != entry.canonical.email.lower()
        assert (entry.canonical.name, entry.canonical.email) in idents


def test_mentions(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    assert len(manifest.mentions) == 3
    history = commits(repo)
    for mention in manifest.mentions:
        assert mention.name in {d.path.rsplit(b"/", 1)[-1] for d in manifest.dropped}
        word = rb"(?<![\w.])" + re.escape(mention.name) + rb"(?!\w)"
        assert re.search(word, history[mention.commit].message)


def reference_kinds(manifest: Manifest) -> set[str]:
    reviewed = {mention.commit for mention in manifest.mentions}
    kinds = set()
    for reference in manifest.references:
        if reference.object == "tag":
            kinds.add("tag")
        elif reference.source in reviewed:
            kinds.add("reviewed")
        elif not reference.kept:
            kinds.add("pruned")
        else:
            kinds.add("full" if len(reference.text) == 40 else "short")
    return kinds


def test_references(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    history = commits(repo)
    numbers: dict[int, list[str]] = {}
    for oid, raw in history.items():
        if match := re.search(rb" \(#(\d+)\)$", raw.message.split(b"\n", 1)[0]):
            numbers.setdefault(int(match.group(1)), []).append(oid)
    assert all(len(oids) == 1 for oids in numbers.values())
    assert len(numbers) == len(history) - 1 - len(manifest.structure.merges)
    for reference in manifest.references:
        if reference.object == "tag":
            message = annotated(repo, reference.source).message
            tip = annotated(repo, reference.source).object
        else:
            message = history[reference.source].message
            tip = reference.source
            assert numbers[reference.number] == [reference.source]
        assert re.search(rb"\b" + reference.text + rb"\b", message)
        assert reference.target.encode().startswith(reference.text)
        assert numbers[reference.target_number] == [reference.target]
        git("merge-base", "--is-ancestor", reference.target, tip, cwd=repo)
        changed = git(
            "diff-tree", "-r", "-z", "--name-only", "--no-commit-id", reference.target, cwd=repo
        )
        paths = set(changed.split(b"\0")) - {b""}
        assert reference.kept == (not paths <= manifest.dropped_paths)
    if manifest.settings == Settings():
        assert reference_kinds(manifest) == {"full", "short", "pruned", "reviewed", "tag"}


def test_structure(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    s = manifest.structure
    history = commits(repo)
    assert len(s.merges) == manifest.settings.branches - (1 if s.octopus else 0)
    assert all(len(history[oid].parents) >= 2 for oid in s.merges)
    assert all(len(history[oid].parents) >= 3 for oid in s.octopus)
    assert len({history[oid].committer.timestamp for oid in s.rebased}) == 1
    assert all(history[oid].encoding == b"ISO-8859-1" for oid in s.encoded_messages)
    everywhere = {path for oid in history for path in tree(repo, oid)}
    assert set(s.odd_names) | set(s.binaries) | set(s.decoys) <= everywhere
    tags = git("for-each-ref", "--format=%(refname:short) %(objecttype)", "refs/tags", cwd=repo)
    assert tags.decode().split() == [
        part for info in s.tags for part in (info.name, "tag" if info.annotated else "commit")
    ]


def test_expectations(generated: tuple[Path, Manifest]) -> None:
    repo, manifest = generated
    tip = tree(repo, manifest.source_tip)
    assert git("rev-parse", "main", cwd=repo).decode().strip() == manifest.source_tip
    assert list(manifest.expect.tip_paths) == sorted(set(tip) - manifest.dropped_paths)
    values = [value for secret in manifest.secrets for value in secret.values]
    for clean in manifest.expect.clean_blobs:
        assert tip[clean.path] == clean.blob
        data = git("cat-file", "blob", clean.blob, cwd=repo)
        assert not any(value in data for value in values)
    assert set(manifest.expect.tags) == {info.name for info in manifest.structure.tags}
    assert date.fromisoformat(manifest.settings.start)


@requires_binary
def test_trufflehog_finds_exactly_the_planted_credentials(
    generated: tuple[Path, Manifest],
) -> None:
    repo, manifest = generated
    findings = scan(repo, "main", TrufflehogConfig())
    found = {value for f in findings for value in f.values if b":" not in value}
    planted = {
        value
        for secret in manifest.secrets
        if secret.kind in ("github", "aws")
        for value in secret.values
    }
    assert found == planted
