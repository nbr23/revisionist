import json
from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, history
from revisionist.cli import main
from revisionist.config import Config
from revisionist.engine import EngineError, VerificationFailed
from revisionist.fakerepo.builder import File, Gitlink, Person, RepoBuilder, Symlink
from revisionist.gitio import all_objects, git, tree_entries
from revisionist.verify import verify

type WriteConfig = Callable[..., Config]

SECRET = "S3CR3T-VALUE-42"


def rules(*entries: tuple[str, str, str], extra: str = "") -> str:
    body = "[scrub]\n" + extra
    for rule_id, kind, pattern in entries:
        body += f"[[scrub.rules]]\nid = \"{rule_id}\"\n{kind} = '{pattern}'\n"
    return body


def secret_rule(extra: str = "") -> str:
    return rules(("secret", "literal", SECRET), extra=extra)


def blob(repo: Path, rev: str, path: str) -> bytes:
    return git("cat-file", "blob", f"{rev}:{path}", cwd=repo)


def leaked(repo: Path, needle: str = SECRET) -> list[str]:
    return [f"{kind} {oid}" for oid, kind, data in all_objects(repo) if needle.encode() in data]


def test_blobs_are_scrubbed_in_every_commit(source: RepoBuilder, write_config: WriteConfig) -> None:
    first = source.commit(
        {"config.ini": f"user=me\npassword={SECRET}\n", "README.md": "hello\n"}, message="init\n"
    )
    second = source.commit({"config.ini": f"user=you\npassword={SECRET}\n"}, message="user\n")
    third = source.commit({"app.py": "print(1)\n"}, message="app\n")
    config = write_config(source.path, body=secret_rule())

    result = engine.rewrite(config)

    out = config.output.repo
    new = result.commit_map
    assert blob(out, new[first], "config.ini") == b"user=me\npassword=***REMOVED***\n"
    assert blob(out, new[second], "config.ini") == b"user=you\npassword=***REMOVED***\n"
    assert blob(out, new[third], "README.md") == blob(source.path, third, "README.md")
    assert dict(result.events.hits) == {"secret": 2}
    assert result.events.scrubbed == {first: (b"config.ini",), second: (b"config.ini",)}
    assert leaked(out) == []


def test_multiline_regex_and_crlf(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit(
        {
            "key.pem": "before\n-----BEGIN KEY-----\nAAAA\nBBBB\n-----END KEY-----\nafter\n",
            "win.txt": f"a\r\ntoken={SECRET}\r\nb\r\n",
        }
    )
    body = rules(
        ("key", "regex", "(?s)-----BEGIN KEY-----.*?-----END KEY-----"),
        ("secret", "literal", SECRET),
    )
    config = write_config(source.path, body=body)
    engine.rewrite(config)
    out = config.output.repo
    assert blob(out, "HEAD", "key.pem") == b"before\n***REMOVED***\nafter\n"
    assert blob(out, "HEAD", "win.txt") == b"a\r\ntoken=***REMOVED***\r\nb\r\n"


def test_commit_and_tag_messages_are_scrubbed(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    oid = source.commit({"a.txt": "a\n"}, message=f"Add creds {SECRET}\n\nbody {SECRET}\n")
    source.tag("v1", message=f"release notes {SECRET}\n")
    config = write_config(source.path, body=secret_rule())

    result = engine.rewrite(config)

    out = config.output.repo
    assert (
        git("log", "-1", "--format=%B", cwd=out)
        == b"Add creds ***REMOVED***\n\nbody ***REMOVED***\n\n"
    )
    assert (
        git("tag", "-l", "--format=%(contents)", "v1", cwd=out)
        == b"release notes ***REMOVED***\n\n"
    )
    assert result.events.messages == [oid]
    assert result.events.tags == ["v1"]
    assert dict(result.events.hits) == {"secret": 3}
    assert leaked(out) == []


def test_messages_can_be_left_alone(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({"a.txt": f"{SECRET}\n"}, message=f"mention {SECRET}\n")
    config = write_config(source.path, body=secret_rule("messages = false\n"))
    result = engine.rewrite(config)
    out = config.output.repo
    assert SECRET.encode() in git("log", "-1", "--format=%B", cwd=out)
    assert blob(out, "HEAD", "a.txt") == b"***REMOVED***\n"
    assert result.events.messages == []


def test_commit_left_empty_by_scrubbing_is_pruned(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"a.txt": "a\n", "token.txt": "token=AAA-SECRET\n"}, message="first\n")
    rotated = source.commit({"token.txt": "token=BBB-SECRET\n"}, message="rotate\n")
    source.commit({"b.txt": "b\n"}, message="later\n")
    body = rules(("old", "literal", "AAA-SECRET"), ("new", "literal", "BBB-SECRET"))
    config = write_config(source.path, body=body)

    result = engine.rewrite(config)

    assert result.commit_map[rotated] is None
    subjects = git("log", "--format=%s", "--reverse", cwd=config.output.repo).decode().split()
    assert subjects == ["first", "later"]


def binary_repo(source: RepoBuilder, secret: bool = True) -> None:
    payload = b"\x89PNG\r\n\x1a\n\0\0" + (SECRET.encode() if secret else b"pixels")
    source.commit({"assets/logo.png": File(payload), "a.txt": f"{SECRET}\n"}, message="init\n")


def test_binary_match_fails_without_leaking(
    source: RepoBuilder, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    binary_repo(source)
    config = write_config(source.path, body=secret_rule())
    with pytest.raises(EngineError) as raised:
        engine.rewrite(config)
    message = str(raised.value)
    assert "assets/logo.png (rules: secret)" in message
    assert SECRET not in message
    assert not config.output.repo.exists()

    assert main(["rewrite", "--config", str(config.path)]) == 2
    captured = capsys.readouterr()
    assert "assets/logo.png" in captured.err
    assert SECRET not in captured.out + captured.err


def test_binary_skip_leaves_file_untouched(source: RepoBuilder, write_config: WriteConfig) -> None:
    binary_repo(source)
    config = write_config(source.path, body=secret_rule('binary = "skip"\n'))
    result = engine.rewrite(config)
    out = config.output.repo
    assert blob(out, "HEAD", "assets/logo.png") == blob(source.path, "HEAD", "assets/logo.png")
    assert blob(out, "HEAD", "a.txt") == b"***REMOVED***\n"
    assert list(result.events.binary.values()) == [((b"assets/logo.png", ("secret",)),)]


def test_binary_without_match_is_fine(source: RepoBuilder, write_config: WriteConfig) -> None:
    binary_repo(source, secret=False)
    config = write_config(source.path, body=secret_rule())
    result = engine.rewrite(config)
    assert result.events.binary == {}


def test_symlink_targets_are_scrubbed_and_gitlinks_untouched(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"link": Symlink(f"/srv/{SECRET}/data".encode()), "sub": Gitlink("3" * 40)})
    config = write_config(source.path, body=secret_rule())
    engine.rewrite(config)
    entries = {path: (mode, oid) for mode, oid, path in tree_entries(config.output.repo, "HEAD")}
    assert entries[b"sub"] == ("160000", "3" * 40)
    assert blob(config.output.repo, "HEAD", "link") == b"/srv/***REMOVED***/data"


def test_verifier_catches_leaks(source: RepoBuilder, write_config: WriteConfig) -> None:
    source.commit({f"dir-{SECRET}/a.txt": f"{SECRET}\n"}, message=f"msg {SECRET}\n")
    plain = write_config(source.path)
    engine.rewrite(plain)
    strict = write_config(source.path, plain.output.repo, body=secret_rule())
    violations = verify(plain.output.repo, strict, history.read(source.path, "main"))
    kinds = sorted(v.detail.split()[0] for v in violations)
    assert kinds == ["blob", "commit", "tree"]
    assert all(v.check == "secrets" and "rule secret" in v.detail for v in violations)
    assert all(SECRET not in v.detail for v in violations)


def test_identity_matching_a_rule_fails_verification(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"a.txt": "a\n"}, author=Person("Me", "me@corp.example"))
    config = write_config(source.path, body=rules(("domain", "literal", "corp.example")))
    with pytest.raises(VerificationFailed) as raised:
        engine.rewrite(config)
    assert [v.check for v in raised.value.result.violations] == ["secrets"]
    assert "commit" in raised.value.result.violations[0].detail


def test_regex_whose_replacement_still_matches_is_stable(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"app.cfg": f"password={SECRET}\n"})
    body = (
        "[[scrub.rules]]\nid = \"pw\"\nregex = 'password=\\S+'\nreplacement = 'password=<hidden>'\n"
    )
    first = write_config(source.path, body=body)
    engine.rewrite(first)
    assert blob(first.output.repo, "HEAD", "app.cfg") == b"password=<hidden>\n"

    again = write_config(first.output.repo, tmp_path / "again", body=body)
    result = engine.rewrite(again)
    assert git("rev-parse", "HEAD", cwd=again.output.repo) == git(
        "rev-parse", "HEAD", cwd=first.output.repo
    )
    assert dict(result.events.hits) == {}


def test_rule_files_and_reports_never_contain_secrets(
    source: RepoBuilder,
    write_config: WriteConfig,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source.commit({"a.txt": f"{SECRET}\n", "b.txt": "token=abc123\n"}, message=f"m {SECRET}\n")
    (tmp_path / "rules.txt").write_text(f"{SECRET}\nregex:token=\\w+==>token=<t>\n")
    config = write_config(source.path, body='[scrub]\nrule_files = ["rules.txt"]\n')
    report_path = tmp_path / "report.json"

    assert main(["plan", "--config", str(config.path), "--report", str(report_path)]) == 0

    out = capsys.readouterr().out
    report = report_path.read_text()
    assert "rule rules.txt:1: 2" in out
    assert "rule rules.txt:2: 1" in out
    assert json.loads(report)["scrub"]["hits"] == {"rules.txt:1": 2, "rules.txt:2": 1}
    for text in (out, report):
        assert SECRET not in text
        assert "abc123" not in text
