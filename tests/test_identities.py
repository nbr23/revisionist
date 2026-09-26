from collections.abc import Callable
from pathlib import Path

import pytest

from revisionist import engine, history
from revisionist.config import Config
from revisionist.engine import VerificationFailed
from revisionist.fakerepo.builder import Person, RepoBuilder
from revisionist.gitio import git
from revisionist.verify import verify

type WriteConfig = Callable[..., Config]


def mailmap(tmp_path: Path, text: str) -> str:
    path = tmp_path / "secrets" / "mailmap"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return f'[identity]\nmailmap = "{path}"\n'


def people(repo: Path) -> list[str]:
    return git("log", "--format=%an <%ae>|%cn <%ce>", cwd=repo).decode().splitlines()


def tagger(repo: Path, name: str) -> str:
    return git("for-each-ref", "--format=%(taggername) %(taggeremail)", name, cwd=repo).decode()


def test_mailmap_applies_to_authors_committers_and_taggers(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    old = Person("Old Name", "old@corp.example")
    source.commit({"a.txt": "a\n"}, author=old, committer=Person("Bot", "bot@corp.example"))
    source.commit({"b.txt": "b\n"}, author=Person("Keep", "keep@example.com"))
    source.tag("v1", message="release\n", tagger=old)
    body = mailmap(
        tmp_path,
        "New Name <new@example.com> <old@corp.example>\n"
        "Build Bot <bot@example.com> <bot@corp.example>\n",
    )
    config = write_config(source.path, body=body)
    engine.rewrite(config)
    out = config.output.repo
    assert people(out) == [
        "Keep <keep@example.com>|Keep <keep@example.com>",
        "New Name <new@example.com>|Build Bot <bot@example.com>",
    ]
    assert tagger(out, "refs/tags/v1") == "New Name <new@example.com>\n"


def test_mailmap_follows_git_semantics(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"}, author=Person("Special Name", "old@x.example"))
    source.commit({"b.txt": "b\n"}, author=Person("Old Name", "n@x.example"))
    body = mailmap(
        tmp_path,
        "Proper <p@x.example> <old@x.example>\n"
        "Other <o@x.example> Special Name <old@x.example>\n"
        "Case <c@x.example> old name <n@x.example>\n",
    )
    config = write_config(source.path, body=body)
    engine.rewrite(config)
    assert people(config.output.repo) == [
        "Case <c@x.example>|Case <c@x.example>",
        "Other <o@x.example>|Other <o@x.example>",
    ]


def test_verifier_flags_non_canonical_identities_without_naming_them(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    oid = source.commit({"a.txt": "a\n"}, author=Person("Old Name", "old@corp.example"))
    source.tag("v1", message="release\n", tagger=Person("Old Name", "old@corp.example"))
    plain = write_config(source.path)
    engine.rewrite(plain)
    body = mailmap(tmp_path, "New Name <new@example.com> <old@corp.example>\n")
    strict = write_config(source.path, plain.output.repo, body=body)
    violations = verify(plain.output.repo, strict, history.read(source.path, "main"))
    assert [str(v) for v in violations] == [
        f"[mailmap] commit {oid} author is not canonical under the mailmap (3 object(s))"
    ]


def test_chained_mailmap_is_flagged(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"}, author=Person("A", "a@x.example"))
    body = mailmap(tmp_path, "B <b@x.example> <a@x.example>\nC <c@x.example> <b@x.example>\n")
    config = write_config(source.path, body=body)
    with pytest.raises(VerificationFailed) as raised:
        engine.rewrite(config)
    assert [v.check for v in raised.value.result.violations] == ["mailmap"]


def test_identity_matching_a_scrub_rule_passes_once_mapped(
    source: RepoBuilder, write_config: WriteConfig, tmp_path: Path
) -> None:
    source.commit({"a.txt": "a\n"}, author=Person("Me", "me@corp.example"))
    body = mailmap(tmp_path, "Me <me@example.com> <me@corp.example>\n")
    body += '[[scrub.rules]]\nid = "domain"\nliteral = "corp.example"\n'
    config = write_config(source.path, body=body)
    assert engine.rewrite(config).violations == ()
    assert people(config.output.repo) == ["Me <me@example.com>|Me <me@example.com>"]
