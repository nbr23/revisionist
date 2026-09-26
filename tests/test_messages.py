import json
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, report
from revisionist.cli import main
from revisionist.config import Config
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.gitio import git

type WriteConfig = Callable[..., Config]

SECRET = "S3CR3T-VALUE-42"


def message(repo: Path, rev: str) -> bytes:
    return git("cat-file", "-p", rev, cwd=repo).split(b"\n\n", 1)[1]


def settings(tmp_path: Path, *, exclude: bool = True, scrub: bool = False) -> str:
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    body = f'[messages]\noverrides = "{secrets / "messages.json"}"\n'
    if exclude:
        body += '[paths]\nexclude = ["TODO.md"]\n'
    if scrub:
        body += f'[[scrub.rules]]\nid = "secret"\nliteral = "{SECRET}"\n'
    return body


def overrides_file(tmp_path: Path) -> Path:
    return tmp_path / "secrets" / "messages.json"


def write_overrides(tmp_path: Path, entries: dict[str, str | None]) -> None:
    data = {oid: {"message": text} for oid, text in entries.items()}
    overrides_file(tmp_path).write_text(json.dumps(data))


def use_editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "editor.py"
    script.write_text(
        "import pathlib, shutil, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        f"seen = pathlib.Path({str(tmp_path / 'seen')!r})\n"
        "seen.mkdir(exist_ok=True)\n"
        "calls = len(list(seen.iterdir()))\n"
        "shutil.copy(path, seen / str(calls))\n"
        "text = path.read_text()\n" + body
    )
    monkeypatch.setenv("GIT_EDITOR", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")


def seen(tmp_path: Path) -> list[str]:
    folder = tmp_path / "seen"
    return [(folder / str(n)).read_text() for n in range(len(list(folder.iterdir())))]


@pytest.fixture
def flagged(source: RepoBuilder) -> tuple[str, str, str]:
    first = source.commit({"a.txt": "a\n", "TODO.md": "plan\n"}, message="Initial\n")
    second = source.commit({"a.txt": "b\n"}, message="Update a, see TODO.md\n")
    third = source.commit({"b.txt": "c\n"}, message="Unrelated\n")
    return first, second, third


def test_review_saves_overrides_and_rewrite_applies_them(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second, _ = flagged
    config = write_config(source.path, body=settings(tmp_path))
    use_editor(tmp_path, monkeypatch, "path.write_text(text.replace('see TODO.md', 'see notes'))\n")

    assert main(["review", "--config", str(config.path)]) == 0
    assert "Reviewed 2 commit(s), 1 message(s) changed, 0 left for later" in capsys.readouterr().out
    (shown,) = seen(tmp_path)
    assert shown.index(f"@@@ commit {second}\n@@@ mentions: TODO.md\nUpdate a") < shown.index(
        f"@@@ commit {first}\n@@@ dropped: TODO.md (pattern)\nInitial\n"
    )
    assert json.loads(overrides_file(tmp_path).read_text()) == {
        first: {"message": None},
        second: {"message": "Update a, see notes\n"},
    }

    assert main(["review", "--config", str(config.path)]) == 0
    assert capsys.readouterr().out == "Nothing to review\n"

    assert main(["rewrite", "--config", str(config.path)]) == 0
    out = capsys.readouterr().out
    assert "Messages flagged for review: 2 (0 not yet reviewed)" in out
    assert "Messages overridden: 1" in out
    assert message(config.output.repo, "HEAD~1") == b"Update a, see notes\n"
    assert message(config.output.repo, "HEAD~2") == b"Initial\n"


def test_review_all_shows_reviewed_commits_with_their_overrides(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second, _ = flagged
    config = write_config(source.path, body=settings(tmp_path))
    write_overrides(tmp_path, {first: None, second: "Changed before\n"})
    use_editor(tmp_path, monkeypatch, "")
    assert main(["review", "--config", str(config.path), "--all"]) == 0
    assert "Reviewed 2 commit(s), 1 message(s) changed" in capsys.readouterr().out
    (shown,) = seen(tmp_path)
    assert f"@@@ commit {second}\n@@@ mentions: TODO.md\nChanged before\n" in shown


def test_deleted_block_is_left_for_later(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second, _ = flagged
    config = write_config(source.path, body=settings(tmp_path))
    use_editor(tmp_path, monkeypatch, f"path.write_text(text.split('@@@ commit {first}')[0])\n")
    assert main(["review", "--config", str(config.path)]) == 0
    assert "Reviewed 1 commit(s), 0 message(s) changed, 1 left for later" in capsys.readouterr().out
    assert json.loads(overrides_file(tmp_path).read_text()) == {second: {"message": None}}


def test_failing_editor_saves_nothing(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(source.path, body=settings(tmp_path))
    use_editor(tmp_path, monkeypatch, "sys.exit(1)\n")
    assert main(["review", "--config", str(config.path)]) == 2
    assert "the editor exited with an error; nothing was saved" in capsys.readouterr().err
    assert not overrides_file(tmp_path).exists()


def test_invalid_edit_reopens_the_editor(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(source.path, body=settings(tmp_path))
    use_editor(
        tmp_path,
        monkeypatch,
        "if calls == 0:\n"
        "    path.write_text('@@@ commit nope\\n' + text)\n"
        "else:\n"
        "    path.write_text(text.split('@@@ commit nope\\n', 1)[1])\n",
    )
    assert main(["review", "--config", str(config.path)]) == 0
    captured = capsys.readouterr()
    assert "revisionist: line 1: expected '@@@ commit <sha>'" in captured.err
    assert "Reviewed 2 commit(s), 0 message(s) changed, 0 left for later" in captured.out
    _, second = seen(tmp_path)
    assert second.startswith("# error: line 1: expected '@@@ commit <sha>'\n@@@ commit nope\n")


def test_review_needs_an_overrides_file(
    flagged: tuple[str, str, str],
    source: RepoBuilder,
    write_config: WriteConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_config(source.path)
    assert main(["review", "--config", str(config.path)]) == 2
    assert "review needs messages.overrides" in capsys.readouterr().err


def test_overrides_are_translated_and_scrubbed(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n", "TODO.md": "t\n"}, message="one\n")
    parent = source.commit({"a.txt": "b\n"}, message="two\n")
    pruned = source.commit({"TODO.md": "u\n"}, message="three\n")
    last = source.commit({"a.txt": "c\n"}, message="four\n")
    config = write_config(source.path, body=settings(tmp_path, scrub=True))
    text = f"Revert {parent} ({parent[:10]}) after {pruned[:12]}, token {SECRET}\n"
    write_overrides(tmp_path, {last: text, "f" * 40: "stale\n"})

    result = engine.rewrite(config)

    new = result.commit_map[parent]
    assert new is not None and new != parent
    assert message(config.output.repo, "HEAD") == (
        f"Revert {new} ({new[:10]}) after {pruned[:12]}, token ***REMOVED***\n".encode()
    )
    assert result.events.overridden == [last]
    assert result.stale_overrides == 1
    assert "Warning: 1 message override(s) name commits not in the source" in report.summary(result)


def test_tag_messages_translate_old_shas(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first = source.commit({"a.txt": "a\n", "TODO.md": "t\n"}, message="one\n")
    source.tag("v1", message=f"Release built from {first}\n")
    config = write_config(source.path, body=settings(tmp_path))
    result = engine.rewrite(config)
    new = result.commit_map[first]
    assert new is not None and new != first
    assert message(config.output.repo, "refs/tags/v1") == f"Release built from {new}\n".encode()


def test_report_lists_flags(
    flagged: tuple[str, str, str], source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first, second, _ = flagged
    config = write_config(source.path, body=settings(tmp_path))
    write_overrides(tmp_path, {first: None})
    result = engine.plan(config)
    assert report.to_dict(result)["review"] == {
        "flagged": [
            {"commit": second, "reviewed": False, "mentions": ["TODO.md"]},
            {"commit": first, "reviewed": True, "mentions": []},
        ],
        "overridden": [],
        "stale_overrides": 0,
    }
    assert "Messages flagged for review: 2 (1 not yet reviewed; run revisionist review)" in (
        report.summary(result)
    )
