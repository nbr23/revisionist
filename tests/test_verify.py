from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, history
from revisionist.config import Config
from revisionist.errors import RevisionistError
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.gitio import git
from revisionist.verify import Violation, verify


@pytest.fixture
def rewritten(
    source: RepoBuilder, write_config: Callable[..., Config]
) -> tuple[Config, history.History]:
    source.commit({"a.txt": "a\n"})
    source.tag("v1", message="one\n")
    config = write_config(source.path)
    engine.rewrite(config)
    return config, history.read(source.path, "main")


def checks(config: Config, source_history: history.History) -> list[str]:
    return [v.check for v in verify(config.output.repo, config, source_history)]


def test_clean_output_passes(rewritten: tuple[Config, history.History]) -> None:
    config, source_history = rewritten
    assert verify(config.output.repo, config, source_history) == []


def test_unexpected_ref(rewritten: tuple[Config, history.History]) -> None:
    config, source_history = rewritten
    out = config.output.repo
    git("update-ref", "refs/heads/extra", "HEAD", cwd=out)
    git("update-ref", "refs/replace/" + "1" * 40, "HEAD", cwd=out)
    assert verify(out, config, source_history) == [
        Violation("refs", "unexpected ref refs/heads/extra"),
        Violation("refs", f"unexpected ref refs/replace/{'1' * 40}"),
    ]


def test_missing_branch_and_wrong_head(rewritten: tuple[Config, history.History]) -> None:
    config, source_history = rewritten
    out = config.output.repo
    git("update-ref", "refs/heads/other", "HEAD", cwd=out)
    git("symbolic-ref", "HEAD", "refs/heads/other", cwd=out)
    git("update-ref", "-d", "refs/heads/main", cwd=out)
    assert set(map(str, verify(out, config, source_history))) == {
        "[refs] unexpected ref refs/heads/other",
        "[refs] branch refs/heads/main is missing",
        "[refs] HEAD points at refs/heads/other, expected refs/heads/main",
    }


@pytest.mark.parametrize("name", ["FETCH_HEAD", "ORIG_HEAD", "filter-repo"])
def test_leftovers(rewritten: tuple[Config, history.History], name: str) -> None:
    config, source_history = rewritten
    (config.output.repo / ".git" / name).write_text("x")
    assert verify(config.output.repo, config, source_history) == [
        Violation("leftovers", f"{name} is present")
    ]


def test_fsck_failure(rewritten: tuple[Config, history.History]) -> None:
    config, source_history = rewritten
    out = config.output.repo
    tree = git("rev-parse", "HEAD^{tree}", cwd=out).strip().decode()
    bad = f"tree {tree}\nauthor Bad <bad email 1 +0000\ncommitter C <c@x> 1 +0000\n\nm\n"
    git("hash-object", "-t", "commit", "--literally", "-w", "--stdin", cwd=out, input=bad.encode())
    assert checks(config, source_history) == ["fsck"]


def test_not_a_repository(rewritten: tuple[Config, history.History], tmp_path: Path) -> None:
    config, source_history = rewritten
    with pytest.raises(RevisionistError, match="not a git repository"):
        verify(tmp_path / "nowhere", config, source_history)
