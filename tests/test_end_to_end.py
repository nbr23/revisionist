import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from test_trufflehog import CREDS, jsonl, record

from revisionist import worker
from revisionist.cli import main
from revisionist.config import Config
from revisionist.fakerepo.builder import Person, RepoBuilder, digest
from revisionist.gitio import all_objects, git, parse_commit, parse_tag, tree_entries
from revisionist.timeplan import TimePlan

type WriteConfig = Callable[..., Config]

SECRET = "S3CR3T-VALUE-42"
REPLACEMENT = "***REMOVED***"
OLD = Person("Old Name", "old@corp.example")
PNG = b"\x89PNG\r\n\x1a\n\0\0"
REVISIONIST = Path(sys.executable).with_name("revisionist")
HAS_TRUFFLEHOG = shutil.which("trufflehog") is not None


def build(repo: RepoBuilder, leaky_names: bool = False) -> dict[str, str]:
    commits = {}
    commits["root"] = repo.commit(
        {"README.md": "service\n", "TODO.md": "plans\n", "notes/a.md": "notes\n"},
        message="init\n",
        when="2024-03-04T10:00:00+01:00",
        author=OLD,
    )
    commits["config"] = repo.commit(
        {"config.py": f"TOKEN = '{SECRET}'\n", "copy.txt": "plans\n"},
        message=f"add config {SECRET}\n",
        when="2024-03-04T20:00:00+01:00",
    )
    if HAS_TRUFFLEHOG:
        repo.commit(
            {
                "config.env": (
                    f"GITHUB_TOKEN={CREDS.github}\n"
                    f"aws_access_key_id = {CREDS.aws_id}\n"
                    f"aws_secret_access_key = {CREDS.aws_secret}\n"
                )
            },
            when="2024-03-04T21:00:00+01:00",
        )
    if leaky_names:
        commits["leaky"] = repo.commit(
            {f"notes/{SECRET}.md": "notes\n", f"backup-{SECRET}.md": "plans\n", "b.txt": "b\n"},
            message=f"back up plans, see {SECRET}.md\n",
            when="2024-03-04T22:00:00+01:00",
        )
    repo.create_branch("side")
    commits["side"] = repo.commit(
        {"side.txt": "side\n"}, branch="side", when="2024-03-05T11:00:00+01:00", author=OLD
    )
    commits["mention"] = repo.commit(
        {"README.md": "service v2\n"},
        message="Update readme, see TODO.md\n",
        when="2024-03-05T12:00:00+01:00",
    )
    commits["merge"] = repo.merge("side", message="merge side\n", when="2024-03-05T21:00:00+01:00")
    repo.tag("v1", message=f"release {SECRET}\n", when="2024-03-05T22:00:00+01:00")
    repo.tag("light")
    return commits


def body(secrets: Path) -> str:
    secrets.mkdir(exist_ok=True)
    (secrets / "mailmap").write_text("New Name <new@example.com> <old@corp.example>\n")
    trufflehog = "[trufflehog]\nrun = true\n" if HAS_TRUFFLEHOG else ""
    return (
        '[paths]\nexclude = ["TODO.md", "notes"]\n\n'
        f"[scrub]\n[[scrub.rules]]\nid = \"secret\"\nliteral = '{SECRET}'\n\n"
        f'[messages]\noverrides = "{secrets / "messages.json"}"\n\n'
        f'[identity]\nmailmap = "{secrets / "mailmap"}"\n\n'
        '[time]\nzone = "Europe/Paris"\nmode = "outside"\nactive_hours = ["07:00", "23:30"]\n'
        'jitter = "10m"\nseed = 3\noffset = "zone"\n\n'
        f"{trufflehog}"
    )


def write(tmp_path: Path, name: str, source: Path, output: Path) -> Path:
    path = tmp_path / "secrets" / f"{name}.toml"
    text = f'[source]\nrepo = "{source}"\n\n[output]\nrepo = "{output}"\n\n'
    path.write_text(text + body(tmp_path / "secrets"))
    return path


def editor(tmp_path: Path) -> str:
    script = tmp_path / "editor.py"
    script.write_text(
        "import pathlib, shutil, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        f"seen = pathlib.Path({str(tmp_path / 'seen')!r})\n"
        "seen.mkdir(exist_ok=True)\n"
        "shutil.copy(path, seen / str(len(list(seen.iterdir()))))\n"
        "text = path.read_text()\n"
        "path.write_text(text.replace('see TODO.md', 'see the plan'))\n"
    )
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


def revisionist(
    *args: str | Path, git_editor: str | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "GIT_EDITOR": git_editor} if git_editor else None
    return subprocess.run([REVISIONIST, *map(str, args)], capture_output=True, env=env, check=False)


def refs(repo: Path) -> dict[str, str]:
    listing = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()
    return dict(line.split() for line in listing.splitlines())


def run_workflow(tmp_path: Path, source: Path) -> dict[str, subprocess.CompletedProcess[bytes]]:
    config = write(tmp_path, "revisionist", source, tmp_path / "out")
    secrets = tmp_path / "secrets"
    results = {
        "plan": revisionist("plan", "--config", config, "--report", secrets / "plan.json"),
        "review": revisionist("review", "--config", config, git_editor=editor(tmp_path)),
        "rewrite": revisionist("rewrite", "--config", config, "--report", secrets / "rewrite.json"),
        "verify": revisionist("verify", "--config", config),
    }
    for name, proc in results.items():
        assert proc.returncode == 0, (name, proc.stderr.decode())
    return results


def test_every_command_end_to_end(source: RepoBuilder, tmp_path: Path) -> None:
    commits = build(source)
    before = digest(source.path)

    results = run_workflow(tmp_path, source.path)

    secrets = tmp_path / "secrets"
    plan = json.loads((secrets / "plan.json").read_text())
    assert commits["mention"] in {flag["commit"] for flag in plan["review"]["flagged"]}
    assert b"Messages flagged for review" in results["plan"].stdout
    overrides = json.loads((secrets / "messages.json").read_text())
    assert overrides[commits["mention"]] == {"message": "Update readme, see the plan\n"}
    assert results["verify"].stdout == b"Verification passed\n"

    again = revisionist(
        "rewrite", "--config", write(tmp_path, "again", source.path, tmp_path / "out2")
    )
    assert again.returncode == 0, again.stderr.decode()
    out = tmp_path / "out"
    assert refs(out) == refs(tmp_path / "out2")
    assert digest(source.path) == before

    report = json.loads((secrets / "rewrite.json").read_text())
    new = report["commit_map"]
    assert report["commits"]["pruned"] == 0
    assert report["timestamps"]["commits"]
    assert {path for _, _, path in tree_entries(out, "main")} >= {b"README.md", b"side.txt"}
    assert not {b"TODO.md", b"copy.txt"} & {path for _, _, path in tree_entries(out, "main")}
    assert [oid for oid, _, data in all_objects(out) if SECRET.encode() in data] == []
    assert (
        parse_commit(git("cat-file", "commit", new[commits["mention"]], cwd=out)).message
        == b"Update readme, see the plan\n"
    )
    for oid in git("rev-list", "main", cwd=out).decode().split():
        commit = parse_commit(git("cat-file", "commit", oid, cwd=out))
        assert commit.author.email != OLD.email.encode()
    root = parse_commit(git("cat-file", "commit", new[commits["root"]], cwd=out))
    assert root.author.email == b"new@example.com"
    assert len(parse_commit(git("cat-file", "commit", new[commits["merge"]], cwd=out)).parents) == 2
    tag = parse_tag(git("cat-file", "tag", "v1", cwd=out))
    assert tag.message == f"release {REPLACEMENT}\n".encode()
    assert set(refs(out)) == {"refs/heads/main", "refs/tags/v1", "refs/tags/light"}


def written_files(root: Path) -> Iterator[tuple[Path, bytes]]:
    for path in sorted(root.rglob("*")):
        if path.is_file() and "objects" not in path.relative_to(root).parts:
            yield path, path.read_bytes()


def test_secret_never_reaches_output_reports_or_editor(source: RepoBuilder, tmp_path: Path) -> None:
    build(source, leaky_names=True)

    results = run_workflow(tmp_path, source.path)

    secrets = tmp_path / "secrets"
    plan = json.loads((secrets / "plan.json").read_text())
    assert f"notes/{REPLACEMENT}.md" in {entry["path"] for entry in plan["dropped_paths"]}
    assert f"backup-{REPLACEMENT}.md" in {entry["path"] for entry in plan["dropped_paths"]}
    assert [f"{REPLACEMENT}.md"] in [flag["mentions"] for flag in plan["review"]["flagged"]]
    seen = sorted((tmp_path / "seen").iterdir())
    assert seen and f"notes/{REPLACEMENT}.md" in seen[0].read_text()

    needle = SECRET.encode()
    for name, proc in results.items():
        assert needle not in proc.stdout + proc.stderr, name
    for path, data in [*written_files(secrets), *written_files(tmp_path / "seen")]:
        if path.suffix != ".toml":
            assert needle not in data, path
    out = tmp_path / "out"
    for path, data in written_files(out):
        assert needle not in data, path
    assert [oid for oid, _, data in all_objects(out) if needle in data] == []


def secret_config(write_config: WriteConfig, source: RepoBuilder, extra: str = "", **kw) -> Config:
    body = f"[scrub]\n{extra}[[scrub.rules]]\nid = \"secret\"\nliteral = '{SECRET}'\n"
    return write_config(source.path, body=body, **kw)


def test_failed_verification_leaks_nothing(
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source.commit({f"docs/{SECRET}.md": "doc\n", "a.txt": "a\n"})
    source.tag(f"light-{SECRET}")
    config = secret_config(write_config, source)
    report = tmp_path / "report.json"

    assert main(["rewrite", "--config", str(config.path), "--report", str(report)]) == 1
    captured = capsys.readouterr()
    assert not config.output.repo.exists()
    violations = json.loads(report.read_text())["verification"]["violations"]
    detail = f"ref to {source.tip()} matches scrub rule secret"
    assert {"check": "secrets", "detail": detail} in violations
    assert main(["verify", "--config", str(config.path), "--repo", str(source.path)]) == 1
    verified = capsys.readouterr()
    assert "ref to" in verified.err
    for text in (captured.out, captured.err, report.read_text(), verified.out, verified.err):
        assert SECRET not in text


def test_binary_failure_names_redacted_paths(
    source: RepoBuilder, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    source.commit({f"assets/{SECRET}.png": PNG + SECRET.encode()})
    config = secret_config(write_config, source)

    assert main(["rewrite", "--config", str(config.path)]) == 2
    err = capsys.readouterr().err
    assert f"assets/{REPLACEMENT}.png (rules: secret)" in err
    assert SECRET not in err


def test_errors_are_redacted_at_the_cli(
    source: RepoBuilder, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    source.commit({"a.txt": "a\n"})
    config = secret_config(write_config, source, branch=SECRET)

    assert main(["plan", "--config", str(config.path)]) == 2
    assert (
        capsys.readouterr().err == f"revisionist: branch {REPLACEMENT} not found in {source.path}\n"
    )


def test_composite_failure_redacts_locations(
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source.commit({"a.txt": "a\n"})
    findings = tmp_path / "trufflehog.jsonl"
    composite = f"{CREDS.aws_id}:{CREDS.aws_secret}"
    findings.write_bytes(jsonl(record("AWS", CREDS.aws_id, composite, file=f"{SECRET}.env")))
    config = write_config(
        source.path,
        body=(
            f"[scrub]\n[[scrub.rules]]\nid = \"secret\"\nliteral = '{SECRET}'\n\n"
            f'[trufflehog]\nreport = "{findings}"\nrescan = false\n'
        ),
    )

    assert main(["plan", "--config", str(config.path)]) == 2
    err = capsys.readouterr().err
    assert f"AWS finding in {REPLACEMENT}.env" in err
    for value in (SECRET, CREDS.aws_id, CREDS.aws_secret):
        assert value not in err


def test_worker_errors_are_redacted(
    source: RepoBuilder,
    write_config: WriteConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source.commit({"a.txt": "a\n"})
    config = secret_config(write_config, source)
    outcome = worker.Outcome(
        error=f"git-filter-repo exited: Could not parse line: 'M 100644 :1 {SECRET}'",
        log=f"fatal: {SECRET}\n",
    )
    monkeypatch.setattr(worker, "run", lambda job: outcome)

    assert main(["rewrite", "--config", str(config.path)]) == 2
    err = capsys.readouterr().err
    assert f"Could not parse line: 'M 100644 :1 {REPLACEMENT}'" in err
    assert SECRET not in err


def test_unexpected_worker_exceptions_become_errors(make_repo: Callable[..., RepoBuilder]) -> None:
    repo = make_repo("staging")
    repo.commit({"a.txt": "a\n"})

    outcome = worker.run(worker.Job(repo=repo.path, dates=TimePlan()))

    assert outcome.error and outcome.error.startswith("KeyError: ")
    assert "Traceback" in outcome.log
