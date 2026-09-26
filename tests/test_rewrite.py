from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, worker
from revisionist.config import Config, ConfigError
from revisionist.engine import EngineError, VerificationFailed
from revisionist.fakerepo.builder import File, Gitlink, Person, RepoBuilder, Symlink, digest
from revisionist.gitio import git
from revisionist.history import HistoryError
from revisionist.verify import Violation

type WriteConfig = Callable[..., Config]


def refs(repo: Path) -> dict[str, str]:
    listing = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()
    return dict(line.split(" ", 1) for line in listing.splitlines())


def build_rich_history(repo: RepoBuilder) -> None:
    repo.commit(
        {
            "README.md": "# project\n",
            "src/app.py": "print('hi')\n",
            "bin/run": File(b"#!/bin/sh\necho run\n", "100755"),
            "docs/readme-link": Symlink(b"../README.md"),
            "vendor/lib": Gitlink("1" * 40),
            "odd name.txt": "space\n",
            'quote"d.txt': "quote\n",
            "new\nline.txt": "newline\n",
            "tab\there.txt": "tab\n",
            b"latin\xe9.txt": "latin-1 name\n",
            "ünïcode.txt": "unicode\n",
        },
        message="Initial commit\n",
        when="2024-01-02T09:15:00+01:00",
    )
    repo.create_branch("feature")
    repo.commit(
        {"src/feature.py": "feature\n"},
        branch="feature",
        message="Add feature\n",
        when="2024-01-03T11:00:00-07:00",
    )
    repo.commit(
        {"src/app.py": "print('hello')\n"},
        message="Tweak app\n\nWith a body.\n",
        when="2024-01-04T22:30:00+05:45",
        author_when="2024-01-01T08:00:00+14:00",
        committer=Person("Cora Committer", "cora@example.com"),
    )
    repo.merge("feature", message="Merge feature\n", when="2024-01-05T10:00:00+00:00")
    repo.create_branch("a")
    repo.create_branch("b")
    repo.commit({"a.txt": "a\n"}, branch="a")
    repo.commit({"b.txt": "b\n"}, branch="b")
    repo.merge("a", "b", message="Octopus\n")
    repo.tag("v1.0", message="Release 1.0\n", when="2024-01-06T12:00:00-12:00")
    repo.tag("light")
    repo.commit({"bin/run": File(b"#!/bin/sh\necho run\n", "100644")}, message="Drop exec bit\n")
    repo.commit({"docs/readme-link": None, "README.md": "# project\nmore\n"}, message="no newline")
    repo.create_branch("unmerged")
    unmerged = repo.commit({"x.txt": "x\n"}, branch="unmerged")
    repo.tag("unmerged-tag", unmerged, message="not on main\n")


@pytest.fixture
def rich_source(source: RepoBuilder) -> RepoBuilder:
    build_rich_history(source)
    return source


def test_noop_rewrite_preserves_every_sha(
    rich_source: RepoBuilder, write_config: WriteConfig
) -> None:
    before = digest(rich_source.path)
    config = write_config(rich_source.path)

    result = engine.rewrite(config)

    expected = {
        r: o
        for r, o in refs(rich_source.path).items()
        if r in ("refs/heads/main", "refs/tags/v1.0", "refs/tags/light")
    }
    assert refs(config.output.repo) == expected
    commits = git("rev-list", "main", cwd=rich_source.path).decode().split()
    assert result.commit_map == {oid: oid for oid in commits}
    assert result.output == config.output.repo
    assert digest(rich_source.path) == before


def test_output_has_checked_out_worktree(
    rich_source: RepoBuilder, write_config: WriteConfig
) -> None:
    config = write_config(rich_source.path)
    engine.rewrite(config)
    out = config.output.repo
    assert (out / "README.md").read_text() == "# project\nmore\n"
    assert (out / "new\nline.txt").exists()
    assert git("status", "--porcelain", cwd=out) == b""


def test_no_leftovers_in_output(rich_source: RepoBuilder, write_config: WriteConfig) -> None:
    config = write_config(rich_source.path)
    engine.rewrite(config)
    git_dir = config.output.repo / ".git"
    for name in ("filter-repo", "FETCH_HEAD", "ORIG_HEAD"):
        assert not (git_dir / name).exists()
    assert git("reflog", "--all", cwd=config.output.repo) == b""
    assert git("count-objects", "-v", cwd=config.output.repo).startswith(b"count: 0\n")


def test_rewrite_is_deterministic(
    rich_source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first = write_config(rich_source.path, tmp_path / "one")
    second = write_config(rich_source.path, tmp_path / "two")
    engine.rewrite(first)
    engine.rewrite(second)
    assert refs(first.output.repo) == refs(second.output.repo)


def test_bare_source_and_default_branch(
    make_repo: Callable[..., RepoBuilder], write_config: WriteConfig
) -> None:
    repo = make_repo(bare=True, branch="trunk")
    oid = repo.commit({"a.txt": "a\n"})
    config = write_config(repo.path, branch=None)
    engine.rewrite(config)
    assert refs(config.output.repo) == {"refs/heads/trunk": oid}
    assert git("symbolic-ref", "HEAD", cwd=config.output.repo).strip() == b"refs/heads/trunk"


def test_empty_output_directory_is_accepted(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    oid = source.commit({"a.txt": "a\n"})
    output = tmp_path / "empty"
    output.mkdir()
    engine.rewrite(write_config(source.path, output))
    assert refs(output) == {"refs/heads/main": oid}


def test_non_empty_output_is_refused(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"})
    output = tmp_path / "busy"
    output.mkdir()
    (output / "keep.txt").write_text("keep")
    with pytest.raises(EngineError, match="not an empty directory"):
        engine.rewrite(write_config(source.path, output))
    assert [p.name for p in output.iterdir()] == ["keep.txt"]


def test_output_file_is_refused(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"})
    output = tmp_path / "file"
    output.write_text("x")
    with pytest.raises(EngineError, match="not an empty directory"):
        engine.rewrite(write_config(source.path, output))


def test_missing_output_parent_is_refused(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"})
    with pytest.raises(EngineError, match="parent directory"):
        engine.rewrite(write_config(source.path, tmp_path / "missing" / "out"))


def test_output_inside_source_is_refused(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "a\n"})
    with pytest.raises(ConfigError, match="inside source.repo"):
        write_config(source.path, source.path / "out")


def test_sha256_source_is_refused(
    make_repo: Callable[..., RepoBuilder], write_config: WriteConfig
) -> None:
    repo = make_repo(object_format="sha256")
    repo.commit({"a.txt": "a\n"})
    with pytest.raises(HistoryError, match="sha256"):
        engine.rewrite(write_config(repo.path))


def test_missing_branch_is_refused(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "a\n"})
    with pytest.raises(HistoryError, match="not found"):
        engine.rewrite(write_config(source.path, branch="nope"))


def staging_dirs(parent: Path) -> list[Path]:
    return list(parent.glob(".output.revisionist-*"))


def test_worker_failure_removes_staging(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source.commit({"a.txt": "a\n"})
    config = write_config(source.path)
    monkeypatch.setattr(worker, "run", lambda job: worker.Outcome(error="boom", log="details"))
    with pytest.raises(EngineError, match="boom\ndetails"):
        engine.rewrite(config)
    assert staging_dirs(tmp_path) == []
    assert not config.output.repo.exists()


def test_verification_failure_removes_staging(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source.commit({"a.txt": "a\n"})
    config = write_config(source.path)
    monkeypatch.setattr(engine, "verify", lambda *args: [Violation("test", "forced")])
    with pytest.raises(VerificationFailed) as raised:
        engine.rewrite(config)
    assert raised.value.result.violations == (Violation("test", "forced"),)
    assert staging_dirs(tmp_path) == []
    assert not config.output.repo.exists()


def test_plan_discards_output(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    oid = source.commit({"a.txt": "a\n"})
    config = write_config(source.path)
    result = engine.plan(config)
    assert result.output is None
    assert result.commit_map == {oid: oid}
    assert result.violations == ()
    assert not config.output.repo.exists()
