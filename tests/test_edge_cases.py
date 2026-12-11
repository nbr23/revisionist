import json
from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import config as config_module
from revisionist import engine, report
from revisionist.cli import main
from revisionist.config import Config
from revisionist.fakerepo.builder import Person, RepoBuilder
from revisionist.gitio import (
    RawCommit,
    all_objects,
    git,
    parse_commit,
    parse_tag,
    tree_entries,
)
from revisionist.history import HistoryError

type WriteConfig = Callable[..., Config]

SECRET = "S3CR3T-VALUE-42"
REPLACEMENT = "***REMOVED***"
OLD = Person("Old Name", "old@corp.example")
PNG = b"\x89PNG\r\n\x1a\n\0\0"


def full_body(tmp_path: Path, *patterns: str, scrub: str = "", extra: str = "") -> str:
    mailmap = tmp_path / "secrets" / "mailmap"
    mailmap.parent.mkdir(exist_ok=True)
    mailmap.write_text("New Name <new@example.com> <old@corp.example>\n")
    return (
        f"[paths]\nexclude = {json.dumps(list(patterns))}\n\n"
        f"[scrub]\n{scrub}[[scrub.rules]]\nid = \"secret\"\nliteral = '{SECRET}'\n\n"
        '[time]\nzone = "Europe/Paris"\nmode = "outside"\n'
        'active_hours = ["07:00", "23:30"]\noffset = "zone"\n\n'
        f'[identity]\nmailmap = "{mailmap}"\n\n{extra}'
    )


def paths_at(repo: Path, rev: str) -> set[bytes]:
    return {path for _, _, path in tree_entries(repo, rev)}


def blob_at(repo: Path, rev: str, path: bytes) -> bytes:
    (oid,) = [oid for _, oid, name in tree_entries(repo, rev) if name == path]
    return git("cat-file", "blob", oid, cwd=repo)


def raw_commit(repo: Path, rev: str) -> RawCommit:
    return parse_commit(git("cat-file", "commit", rev, cwd=repo))


def leaked(repo: Path) -> list[str]:
    return [f"{kind} {oid}" for oid, kind, data in all_objects(repo) if SECRET.encode() in data]


def refs(repo: Path) -> dict[str, str]:
    listing = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).decode()
    return dict(line.split() for line in listing.splitlines())


@pytest.mark.parametrize("bare", [False, True])
@pytest.mark.parametrize("branch", ["main", None])
def test_empty_source_is_refused(
    make_repo: Callable[..., RepoBuilder],
    write_config: WriteConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bare: bool,
    branch: str | None,
) -> None:
    empty = make_repo(bare=bare)
    config = write_config(empty.path, branch=branch)

    with pytest.raises(HistoryError, match="has no commits"):
        engine.rewrite(config)
    assert main(["plan", "--config", str(config.path)]) == 2
    assert f"revisionist: source {empty.path} has no commits\n" == capsys.readouterr().err
    assert not config.output.repo.exists()
    assert list(tmp_path.glob(".output.revisionist-*")) == []


def test_excluded_roots_under_every_feature(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    root = source.commit({"TODO.md": "plans\n"}, message="root\n", author=OLD)
    source.tag("v0", message="first\n")
    second = source.commit({"a.txt": f"token {SECRET}\n"}, message="second\n", author=OLD)
    orphan = source.commit({"notes/x.md": "notes\n"}, branch="orphan", message="orphan\n")
    merge = source.commit({"notes/x.md": "notes\n"}, parents=[second, orphan], message="merge\n")
    last = source.commit({"b.txt": "b\n"}, message="last\n", author=OLD)
    config = write_config(source.path, body=full_body(tmp_path, "TODO.md", "notes"))

    result = engine.rewrite(config)

    out, new = config.output.repo, result.commit_map
    assert new[root] is None and new[orphan] is None
    kept = git("rev-list", "--reverse", "main", cwd=out).decode().split()
    assert kept[0] == new[second] and kept[-1] == new[last]
    assert git("rev-list", "--merges", "main", cwd=out) == b""
    assert raw_commit(out, kept[0]).parents == ()
    assert "refs/tags/v0" not in refs(out)
    for oid in kept:
        commit = raw_commit(out, oid)
        assert config.time and config.time.is_allowed(commit.committer.timestamp)
        assert (commit.author.name, commit.author.email) in {
            (b"New Name", b"new@example.com"),
            (b"Ada Author", b"ada@example.com"),
        }
    assert raw_commit(out, new[second]).author.email == b"new@example.com"
    assert paths_at(out, "main") == {b"a.txt", b"b.txt"}
    assert leaked(out) == []
    assert new[merge] is None or len(raw_commit(out, new[merge]).parents) == 1


def test_rename_with_modification_is_not_followed(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"TODO.md": "plans\n", "a.txt": "a\n"})
    renamed = source.commit({"TODO.md": None, "plans.txt": "plans\nmore\n"})
    config = write_config(source.path, body=full_body(tmp_path, "TODO.md"))

    result = engine.rewrite(config)

    out = config.output.repo
    assert paths_at(out, "main") == {b"a.txt", b"plans.txt"}
    assert blob_at(out, "main", b"plans.txt") == b"plans\nmore\n"
    assert {e.reason for e in result.dropped[renamed]} == {"pattern"}


def test_renaming_into_an_excluded_path_removes_the_blob_from_earlier_commits(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first = source.commit({"a.txt": "shared\n", "keep.txt": "keep\n"})
    moved = source.commit({"a.txt": None, "TODO.md": "shared\n"})
    config = write_config(source.path, body=full_body(tmp_path, "TODO.md"))

    result = engine.rewrite(config)

    new = result.commit_map
    assert new[moved] is None
    assert paths_at(config.output.repo, new[first]) == {b"keep.txt"}
    assert [(e.path, e.reason) for e in result.dropped[first]] == [(b"a.txt", "content")]
    assert [(e.path, e.reason) for e in result.dropped[moved]] == [(b"TODO.md", "pattern")]


def test_copy_on_a_merged_side_branch_is_dropped(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"TODO.md": "plans\n", "a.txt": "a\n"})
    source.create_branch("side")
    copied = source.commit({"copy.md": "plans\n"}, branch="side")
    source.commit({"b.txt": "b\n"})
    source.merge("side")
    config = write_config(source.path, body=full_body(tmp_path, "TODO.md"))

    result = engine.rewrite(config)

    assert paths_at(config.output.repo, "main") == {b"a.txt", b"b.txt"}
    assert [(e.path, e.reason) for e in result.dropped[copied]] == [(b"copy.md", "content")]


def test_excluded_content_matching_a_rule_is_dropped_not_scrubbed(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"TODO.md": f"{SECRET}\n", "a.txt": "a\n"})
    copied = source.commit({"copy.txt": f"{SECRET}\n"}, message="copy\n")
    source.commit({"b.txt": "b\n"})
    config = write_config(source.path, body=full_body(tmp_path, "TODO.md"))

    result = engine.rewrite(config)

    assert dict(result.events.hits) == {}
    assert result.events.scrubbed == {}
    assert result.commit_map[copied] is None
    assert leaked(config.output.repo) == []


@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        ((), [{b"a.txt", b"x"}, {b"a.txt", b"x/y"}, {b"a.txt", b"x"}]),
        (("x",), [{b"a.txt"}, None, None]),
        (("x/y",), [{b"a.txt", b"x"}, {b"a.txt"}, {b"a.txt", b"x"}]),
    ],
)
def test_file_and_directory_swaps(
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    patterns: tuple[str, ...],
    expected: list[set[bytes] | None],
) -> None:
    commits = [
        source.commit({"x": f"file {SECRET}\n", "a.txt": "a\n"}),
        source.commit({"x": None, "x/y": "dir\n"}),
        source.commit({"x/y": None, "x": "file again\n"}),
    ]
    config = write_config(source.path, body=full_body(tmp_path, *patterns))

    result = engine.rewrite(config)

    out, new = config.output.repo, result.commit_map
    for commit, paths in zip(commits, expected, strict=True):
        if paths is None:
            assert new[commit] is None
            continue
        target = new[commit]
        assert target and paths_at(out, target) == paths
    if b"x" in (expected[0] or set()):
        first = new[commits[0]]
        assert first and blob_at(out, first, b"x") == f"file {REPLACEMENT}\n".encode()
    assert leaked(out) == []


def test_binary_without_match_under_skip_is_not_reported(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"logo.png": PNG + b"pixels", "a.txt": f"{SECRET}\n"})
    config = write_config(source.path, body=full_body(tmp_path, scrub='binary = "skip"\n'))

    result = engine.rewrite(config)

    assert result.events.binary == {}
    assert blob_at(config.output.repo, "main", b"logo.png") == PNG + b"pixels"
    assert "Binary files left unscrubbed" not in report.summary(result)


def test_excluded_binaries_with_matches_do_not_fail(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"keys/key.bin": PNG + SECRET.encode(), "a.txt": "a\n"})
    copied = source.commit({"assets/key.bin": PNG + SECRET.encode()})
    config = write_config(source.path, body=full_body(tmp_path, "keys"))

    result = engine.rewrite(config)

    assert result.events.binary == {}
    assert result.commit_map[copied] is None
    assert paths_at(config.output.repo, "main") == {b"a.txt"}
    assert leaked(config.output.repo) == []


def test_same_binary_at_two_paths_under_skip_is_reported_for_both(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    commit = source.commit({"a.png": PNG + SECRET.encode(), "b/a.png": PNG + SECRET.encode()})
    config = write_config(source.path, body=full_body(tmp_path, scrub='binary = "skip"\n'))

    result = engine.rewrite(config)

    assert sorted(result.events.binary[commit]) == [
        (b"a.png", ("secret",)),
        (b"b/a.png", ("secret",)),
    ]
    summary = report.summary(result)
    assert "Binary files left unscrubbed: 2\n  a.png\n  b/a.png\n" in summary


def test_odd_names_through_a_real_rewrite(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first = source.commit(
        {
            b"latin\xe9.txt": "private\n",
            "new\nline.txt": "private too\n",
            b"dir\xff/inner.txt": "inner\n",
            'quote"d.txt': f"key {SECRET}\n",
            "keep.txt": "keep\n",
        },
        author=OLD,
    )
    second = source.commit({"keep.txt": "keep 2\n"}, message="Forget inner.txt\n")
    body = full_body(tmp_path, "latin?.txt", "new?line.txt", "dir?")
    config = write_config(source.path, body=body)

    result = engine.rewrite(config)

    out = config.output.repo
    assert paths_at(out, "main") == {b'quote"d.txt', b"keep.txt"}
    assert blob_at(out, "main", b'quote"d.txt') == f"key {REPLACEMENT}\n".encode()
    data = report.to_dict(result)
    assert {entry["path"] for entry in data["dropped_paths"]} == {
        "latin\\xe9.txt",
        "new\\nline.txt",
        "dir\\xff/inner.txt",
    }
    assert data["scrub"]["scrubbed_paths"] == [{"commit": first, "path": 'quote"d.txt'}]
    assert [(f["commit"], f["mentions"]) for f in data["review"]["flagged"]] == [
        (second, ["inner.txt"]),
        (first, []),
    ]
    summary = report.summary(result)
    assert "  new\\nline.txt (by pattern, 1 commit(s))\n" in summary
    assert "new\nline" not in summary


def test_latin1_messages_are_reencoded_and_scrubbed(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    first = source.commit(
        {"a.txt": "a\n"},
        message="Café notes ".encode("latin-1") + SECRET.encode() + b"\n",
        encoding="ISO-8859-1",
        author=OLD,
    )
    second = source.commit(
        {"b.txt": "b\n"}, message="Résumé draft\n".encode("latin-1"), encoding="ISO-8859-1"
    )
    tag_message = b"Tag caf\xe9 " + SECRET.encode() + b"\n"
    source.tag("v1", message=tag_message)
    overrides = tmp_path / "secrets" / "messages.json"
    body = full_body(
        tmp_path,
        scrub="[[scrub.rules]]\nid = \"cafe\"\nliteral = 'Café'\nreplacement = 'Coffee'\n",
        extra=f'[messages]\noverrides = "{overrides}"\n',
    )
    config = write_config(source.path, body=body)
    overrides.write_text(json.dumps({second: {"message": "Résumé final, café\n"}}))

    result = engine.rewrite(config)

    out, new = config.output.repo, result.commit_map
    assert raw_commit(source.path, first).encoding == b"ISO-8859-1"
    for oid, message in (
        (new[first], f"Coffee notes {REPLACEMENT}\n".encode()),
        (new[second], "Résumé final, café\n".encode()),
    ):
        assert oid
        commit = raw_commit(out, oid)
        assert commit.encoding is None
        assert commit.message == message
    tag = parse_tag(git("cat-file", "tag", "v1", cwd=out))
    assert tag.message == b"Tag caf\xe9 " + REPLACEMENT.encode() + b"\n"
    assert leaked(out) == []

    again = tmp_path / "again.toml"
    again.write_text(
        f'[source]\nrepo = "{out}"\nbranch = "main"\n\n'
        f'[output]\nrepo = "{tmp_path / "again"}"\n\n{body}'
    )
    second_run = engine.rewrite(config_module.load(again))
    assert refs(tmp_path / "again") == refs(out)
    assert second_run.stale_overrides == 1
