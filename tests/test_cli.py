from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist.cli import main
from revisionist.config import Config
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.gitio import git


@pytest.fixture
def config(source: RepoBuilder, write_config: Callable[..., Config]) -> Config:
    source.commit({"a.txt": "a\n"})
    source.commit({"b.txt": "b\n"})
    return write_config(source.path)


def test_rewrite_then_verify(config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rewrite", "--config", str(config.path)]) == 0
    out = capsys.readouterr().out
    assert f"Output: {config.output.repo}\n" in out
    assert "Commits: 2 in, 2 out, 0 pruned\n" in out
    assert "Verification: passed\n" in out

    assert main(["verify", "--config", str(config.path)]) == 0
    assert capsys.readouterr().out == "Verification passed\n"


def test_verify_reports_violations(config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    main(["rewrite", "--config", str(config.path)])
    git("update-ref", "refs/heads/extra", "HEAD", cwd=config.output.repo)
    capsys.readouterr()
    assert main(["verify", "--config", str(config.path)]) == 1
    assert "[refs] unexpected ref refs/heads/extra" in capsys.readouterr().err


def test_verify_explicit_repo(
    config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["rewrite", "--config", str(config.path)])
    moved = tmp_path / "moved"
    config.output.repo.rename(moved)
    assert main(["verify", "--config", str(config.path), "--repo", str(moved)]) == 0


def test_errors_exit_with_2(config: Config, capsys: pytest.CaptureFixture[str]) -> None:
    config.output.repo.mkdir()
    (config.output.repo / "file").write_text("x")
    assert main(["rewrite", "--config", str(config.path)]) == 2
    assert "not an empty directory" in capsys.readouterr().err


def test_bad_config_exits_with_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rewrite", "--config", str(tmp_path / "missing.toml")]) == 2
    assert "revisionist: config file not found" in capsys.readouterr().err
