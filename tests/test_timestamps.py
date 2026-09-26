from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from revisionist import engine, history, report
from revisionist.config import Config
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.gitio import CatFile, git, parse_commit, parse_tag
from revisionist.verify import verify

type WriteConfig = Callable[..., Config]

EVENINGS = '[time]\nzone = "Europe/Paris"\nmode = "outside"\nactive_hours = ["07:00", "23:30"]\n'


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def dates(repo: Path, rev: str) -> tuple[tuple[int, bytes], tuple[int, bytes]]:
    with CatFile(repo) as cat:
        raw = parse_commit(cat.read(rev)[1])
    return (raw.author.timestamp, raw.author.offset), (
        raw.committer.timestamp,
        raw.committer.offset,
    )


def tagger(repo: Path, name: str) -> tuple[int, bytes]:
    with CatFile(repo) as cat:
        raw = parse_tag(cat.read(f"refs/tags/{name}")[1])
    assert raw.tagger is not None
    return raw.tagger.timestamp, raw.tagger.offset


def test_business_hours_commits_are_moved(source: RepoBuilder, write_config: WriteConfig) -> None:
    first = source.commit({"a.txt": "1\n"}, when="2024-01-02T07:30:00+01:00")
    second = source.commit({"a.txt": "2\n"}, when="2024-01-02T10:00:00+01:00")
    third = source.commit({"a.txt": "3\n"}, when="2024-01-02T14:00:00+01:00")
    last = source.commit({"a.txt": "4\n"}, when="2024-01-02T19:00:00+01:00")
    source.tag("v1", message="release\n", when="2024-01-02T12:00:00+01:00")
    config = write_config(source.path, body=EVENINGS)

    result = engine.rewrite(config)

    out, new = config.output.repo, result.commit_map
    policy = config.time
    assert policy is not None and result.dates is not None
    assert new[first] == first
    for old in (first, second, third, last):
        author, committer = dates(out, new[old])
        planned = result.dates.commits[old]
        assert author == (planned.author.timestamp, planned.author.offset)
        assert committer == (planned.committer.timestamp, planned.committer.offset)
        assert policy.is_allowed(committer[0])
    assert dates(out, new[second])[1][0] != at("2024-01-02T10:00:00+01:00")
    assert dates(out, new[last])[1] == (at("2024-01-02T19:00:00+01:00"), b"+0100")
    assert tagger(out, "v1") == (at("2024-01-02T19:00:00+01:00"), b"+0100")


def test_compliant_history_keeps_its_shas(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "1\n"}, when="2024-01-02T12:45:00+05:45")
    source.commit({"a.txt": "2\n"}, when="2024-01-02T20:00:00+01:00")
    source.commit({"a.txt": "3\n"}, when="2024-01-02T20:00:00+01:00")
    source.tag("v1", message="release\n", when="2024-01-02T09:00:00-12:00")
    config = write_config(source.path, body=EVENINGS)
    result = engine.rewrite(config)
    assert all(old == new for old, new in result.commit_map.items())
    assert source.git("rev-parse", "refs/tags/v1") == git(
        "rev-parse", "refs/tags/v1", cwd=config.output.repo
    )


@pytest.mark.parametrize(
    ("mode", "expected"), [("keep", b"+0545"), ("zone", b"+0100"), ("+0200", b"+0200")]
)
def test_offset_modes(
    source: RepoBuilder, write_config: WriteConfig, mode: str, expected: bytes
) -> None:
    oid = source.commit({"a.txt": "a\n"}, when="2024-01-03T00:45:00+05:45")
    source.tag("v1", message="release\n", when="2024-01-03T01:00:00+05:45")
    config = write_config(source.path, body=EVENINGS + f'offset = "{mode}"\n')
    result = engine.rewrite(config)
    out = config.output.repo
    author, committer = dates(out, result.commit_map[oid] or "")
    assert author == committer == (at("2024-01-03T00:45:00+05:45"), expected)
    assert tagger(out, "v1") == (at("2024-01-03T01:00:00+05:45"), expected)


def test_tag_on_a_pruned_commit_keeps_a_valid_date(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    kept = source.commit({"a.txt": "a\n"}, when="2024-01-02T19:00:00+01:00")
    source.commit({"TODO.md": "t\n"}, when="2024-01-02T20:00:00+01:00")
    source.tag("v1", message="release\n", when="2024-01-02T19:30:00+01:00")
    config = write_config(source.path, body='[paths]\nexclude = ["TODO.md"]\n' + EVENINGS)
    result = engine.rewrite(config)
    out = config.output.repo
    assert (
        git("rev-parse", "refs/tags/v1^{commit}", cwd=out).decode().strip()
        == result.commit_map[kept]
    )
    assert tagger(out, "v1") == (at("2024-01-02T20:00:00+01:00"), b"+0100")


def test_verifier_catches_time_violations(source: RepoBuilder, write_config: WriteConfig) -> None:
    noon = source.commit({"a.txt": "1\n"}, when="2024-01-02T12:00:00+01:00")
    older = source.commit({"a.txt": "2\n"}, when="2024-01-02T11:00:00+01:00")
    late = source.commit(
        {"a.txt": "3\n"},
        when="2024-01-02T20:00:00+01:00",
        author_when="2024-01-02T21:00:00+01:00",
    )
    source.tag("v1", message="release\n", when="2024-01-02T19:00:00+01:00")
    plain = write_config(source.path)
    engine.rewrite(plain)
    strict = write_config(source.path, plain.output.repo, body=EVENINGS)
    violations = verify(plain.output.repo, strict, history.read(source.path, "main"))
    assert {v.check for v in violations} == {"time"}
    assert [v.detail for v in violations] == [
        f"commit {noon} author date 2024-01-02T12:00:00+01:00 is outside allowed time",
        f"commit {noon} committer date 2024-01-02T12:00:00+01:00 is outside allowed time",
        f"commit {older} author date 2024-01-02T11:00:00+01:00 is outside allowed time",
        f"commit {older} committer date 2024-01-02T11:00:00+01:00 is outside allowed time",
        f"commit {older} committer date is earlier than parent {noon}",
        f"commit {late} author date is later than its committer date",
        "tag refs/tags/v1 tagger date is earlier than its target's committer date",
    ]


def test_verifier_checks_offsets(source: RepoBuilder, write_config: WriteConfig) -> None:
    oid = source.commit({"a.txt": "1\n"}, when="2024-01-03T00:45:00+05:45")
    plain = write_config(source.path)
    engine.rewrite(plain)
    strict = write_config(source.path, plain.output.repo, body=EVENINGS + 'offset = "zone"\n')
    violations = verify(plain.output.repo, strict, history.read(source.path, "main"))
    assert [v.detail for v in violations] == [
        f"commit {oid} {role} offset +0545 is not the expected +0100"
        for role in ("author", "committer")
    ]


def test_verifier_checks_the_cap(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "1\n"}, when="2024-01-02T19:00:00+01:00")
    last = source.commit({"a.txt": "2\n"}, when="2024-01-02T20:00:00+01:00")
    config = write_config(source.path, body=EVENINGS)
    engine.rewrite(config)
    full = history.read(source.path, "main")
    truncated = replace(full, commits=full.commits[:1])
    assert verify(config.output.repo, config, full) == []
    assert [v.detail for v in verify(config.output.repo, config, truncated)] == [
        f"commit {last} {role} date 2024-01-02T20:00:00+01:00 is later than the latest source date"
        for role in ("author", "committer")
    ]


def test_report_lists_redated_commits(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": "1\n"}, when="2024-01-02T07:30:00+01:00")
    moved = source.commit({"a.txt": "2\n"}, when="2024-01-02T12:00:00+01:00")
    source.commit({"a.txt": "3\n"}, when="2024-01-02T19:00:00+01:00")
    source.tag("v1", message="release\n", when="2024-01-02T12:30:00+01:00")
    config = write_config(source.path, body=EVENINGS)
    result = engine.plan(config)
    assert result.dates is not None
    planned = result.dates.commits[moved].committer
    timestamps = report.to_dict(result)["timestamps"]
    assert timestamps["commits"] == [
        {
            "commit": moved,
            "author": {
                "from": f"{at('2024-01-02T12:00:00+01:00')} +0100",
                "to": f"{planned.timestamp} +0100",
            },
            "committer": {
                "from": f"{at('2024-01-02T12:00:00+01:00')} +0100",
                "to": f"{planned.timestamp} +0100",
            },
        }
    ]
    assert [entry["tag"] for entry in timestamps["tags"]] == ["v1"]
    assert "Timestamps: 1 commit(s) and 1 tag(s) re-dated" in report.summary(result)
