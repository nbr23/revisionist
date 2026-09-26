import json
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, history, report
from revisionist.cli import main
from revisionist.config import Config
from revisionist.engine import EngineError, RewriteResult
from revisionist.fakerepo.builder import Gitlink, RepoBuilder
from revisionist.gitio import git, tree_entries
from revisionist.paths import DroppedPath
from revisionist.verify import verify

type WriteConfig = Callable[..., Config]


def paths_config(patterns: list[str], follow: bool = True) -> str:
    return f"[paths]\nexclude = {json.dumps(patterns)}\nfollow_content = {str(follow).lower()}\n"


def files(repo: Path, rev: str = "HEAD") -> dict[bytes, str]:
    return {path: oid for _, oid, path in tree_entries(repo, rev)}


def subjects(repo: Path) -> list[str]:
    return git("log", "--format=%s", "--reverse", "HEAD", cwd=repo).decode().splitlines()


def run(source: RepoBuilder, write_config: WriteConfig, *patterns: str, follow: bool = True):
    config = write_config(source.path, body=paths_config(list(patterns), follow))
    return config, engine.rewrite(config)


def test_patterns_are_anchored(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"TODO.md": "root\n", "src/TODO.md": "nested\n", "a.txt": "a\n"})
    config, result = run(source, write_config, "TODO.md")
    assert set(files(config.output.repo)) == {b"src/TODO.md", b"a.txt"}
    assert list(result.dropped.values()) == [(DroppedPath(b"TODO.md", "pattern"),)]


def test_any_depth_and_directory_patterns(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit(
        {
            "TODO.md": "root\n",
            "src/TODO.md": "nested\n",
            "notes/a.md": "a\n",
            "notes/deep/b.md": "b\n",
            "notesx/c.md": "c\n",
        }
    )
    config, _ = run(source, write_config, "**/TODO.md", "notes")
    assert set(files(config.output.repo)) == {b"notesx/c.md"}


def test_commits_touching_only_excluded_files_are_pruned(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"a.txt": "a\n"}, message="base\n")
    only_add = source.commit({"TODO.md": "todo\n"}, message="add todo\n")
    source.commit({"a.txt": "a2\n", "TODO.md": "todo2\n"}, message="mixed\n")
    only_delete = source.commit({"TODO.md": None}, message="drop todo\n")
    source.commit({"b.txt": "b\n"}, message="after\n")

    config, result = run(source, write_config, "TODO.md")

    assert subjects(config.output.repo) == ["base", "mixed", "after"]
    assert result.commit_map[only_add] is None
    assert result.commit_map[only_delete] is None
    assert files(config.output.repo) == {
        b"a.txt": files(source.path)[b"a.txt"],
        b"b.txt": files(source.path)[b"b.txt"],
    }


def test_root_with_only_excluded_files_is_pruned(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"TODO.md": "todo\n"}, message="root\n")
    source.commit({"a.txt": "a\n"}, message="second\n")
    config, _ = run(source, write_config, "TODO.md")
    assert subjects(config.output.repo) == ["second"]
    assert git("rev-list", "--max-parents=0", "HEAD", cwd=config.output.repo).count(b"\n") == 1


def test_merge_becomes_degenerate(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "a\n"}, message="base\n")
    source.create_branch("side")
    source.commit({"TODO.md": "todo\n"}, branch="side", message="side todo\n")
    source.commit({"b.txt": "b\n"}, message="main work\n")
    source.merge("side", message="merge side\n")
    source.commit({"c.txt": "c\n"}, message="after merge\n")

    config, _ = run(source, write_config, "TODO.md")

    out = config.output.repo
    assert git("rev-list", "--merges", "HEAD", cwd=out) == b""
    assert subjects(out) == ["base", "main work", "after merge"]


def test_merge_with_real_changes_survives(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "a\n"}, message="base\n")
    source.create_branch("side")
    source.commit({"s.txt": "s\n", "TODO.md": "t\n"}, branch="side", message="side\n")
    source.commit({"b.txt": "b\n"}, message="main\n")
    source.merge("side", message="merge side\n")
    config, _ = run(source, write_config, "TODO.md")
    out = config.output.repo
    assert git("rev-list", "--merges", "--count", "HEAD", cwd=out).strip() == b"1"
    assert set(files(out)) == {b"a.txt", b"b.txt", b"s.txt"}


def test_content_follow_catches_copies_and_renames(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"TODO.md": "private plans\n", "a.txt": "a\n"})
    source.commit({"docs/old-todo.txt": "private plans\n"}, message="copy\n")
    rename = source.commit({"TODO.md": None, "plans.txt": "private plans\n"}, message="rename\n")

    config, result = run(source, write_config, "TODO.md")

    assert set(files(config.output.repo)) == {b"a.txt"}
    assert result.dropped[rename] == (
        DroppedPath(b"TODO.md", "pattern"),
        DroppedPath(b"plans.txt", "content"),
    )


def test_content_follow_removes_a_modified_file_instead_of_keeping_its_old_version(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    root = source.commit({"TODO.md": "private plans\n", "notes.txt": "harmless\n"})
    leak = source.commit({"notes.txt": "private plans\n"}, message="leak\n")
    source.commit({"a.txt": "a\n"}, message="later\n")

    config, result = run(source, write_config, "TODO.md")

    out = config.output.repo
    assert set(files(out, result.commit_map[root])) == {b"notes.txt"}
    assert set(files(out, result.commit_map[leak])) == set()
    assert set(files(out)) == {b"a.txt"}
    assert result.dropped[leak] == (DroppedPath(b"notes.txt", "content"),)


def test_content_follow_can_be_disabled(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"TODO.md": "private plans\n", "copy.txt": "private plans\n"})
    config, _ = run(source, write_config, "TODO.md", follow=False)
    assert set(files(config.output.repo)) == {b"copy.txt"}


def test_empty_blob_is_exempt_from_content_follow(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"TODO.md": "", "keep.txt": "", "a.txt": "a\n"})
    config, _ = run(source, write_config, "TODO.md")
    assert set(files(config.output.repo)) == {b"keep.txt", b"a.txt"}


def test_gitlink_under_excluded_path(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"vendor/secret": Gitlink("2" * 40), "a.txt": "a\n"})
    config, _ = run(source, write_config, "vendor")
    assert set(files(config.output.repo)) == {b"a.txt"}


def test_tags_on_pruned_commits_are_retargeted(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"TODO.md": "t0\n"}, message="root todo\n")
    source.tag("v0", message="v0\n")
    source.commit({"a.txt": "a\n"}, message="base\n")
    source.commit({"TODO.md": "t1\n"}, message="todo\n")
    source.tag("v1", message="v1\n")
    source.tag("light")

    config, _ = run(source, write_config, "TODO.md")

    out = config.output.repo
    base = git("rev-parse", "HEAD", cwd=out).strip()
    assert git("rev-parse", "v1^{commit}", "light", cwd=out).split() == [base, base]
    assert git("tag", "--list", cwd=out).split() == [b"light", b"v1"]


def test_everything_pruned_is_an_error(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"TODO.md": "t\n"})
    config = write_config(source.path, body=paths_config(["TODO.md"]))
    with pytest.raises(EngineError, match="every commit on main would be pruned"):
        engine.rewrite(config)
    assert not config.output.repo.exists()


def test_verifier_catches_excluded_paths_and_content(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"TODO.md": "secret plan\n", "copy.txt": "secret plan\n", "a.txt": "a\n"})
    plain = write_config(source.path)
    engine.rewrite(plain)
    strict = write_config(source.path, plain.output.repo, body=paths_config(["TODO.md"]))
    source_history = history.read(source.path, "main")
    violations = verify(plain.output.repo, strict, source_history)
    assert [v.check for v in violations] == ["paths", "content"]
    assert "TODO.md" in violations[0].detail


def plan_result(source: RepoBuilder, write_config: WriteConfig) -> tuple[Config, RewriteResult]:
    source.commit({"TODO.md": "todo\n", "a.txt": "a\n"})
    source.commit({"copy.txt": "todo\n"})
    config = write_config(source.path, body=paths_config(["TODO.md"]))
    return config, engine.plan(config)


def test_report_lists_dropped_paths(source: RepoBuilder, write_config: WriteConfig) -> None:
    _, result = plan_result(source, write_config)
    data = report.to_dict(result)
    assert data["output"] is None
    assert data["commits"] == {"total": 2, "kept": 1, "pruned": 1}
    assert [(d["path"], d["reason"]) for d in data["dropped_paths"]] == [
        ("TODO.md", "pattern"),
        ("copy.txt", "content"),
    ]
    assert data["verification"] == {"passed": True, "violations": []}
    text = report.summary(result)
    assert "Output: none (dry run)" in text
    assert "  TODO.md (by pattern, 1 commit(s))" in text
    assert "  copy.txt (by content, 1 commit(s))" in text


def test_cli_plan_writes_private_report(
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, _ = plan_result(source, write_config)
    target = tmp_path / "report.json"
    assert main(["plan", "--config", str(config.path), "--report", str(target)]) == 0
    assert "Dropped paths: 2" in capsys.readouterr().out
    assert json.loads(target.read_text())["commits"]["pruned"] == 1
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not config.output.repo.exists()


def test_cli_refuses_report_inside_repositories(
    source: RepoBuilder, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = plan_result(source, write_config)
    inside = source.path / "report.json"
    assert main(["plan", "--config", str(config.path), "--report", str(inside)]) == 2
    assert "must not be inside" in capsys.readouterr().err
    assert not inside.exists()
