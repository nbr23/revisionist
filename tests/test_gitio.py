import pytest

from revisionist.fakerepo.builder import RepoBuilder
from revisionist.gitio import (
    CatFile,
    GitError,
    Ident,
    all_objects,
    parse_commit,
    parse_ident,
    parse_tag,
)


def test_parse_ident() -> None:
    assert parse_ident(b"Ada B. Author <ada@example.com> 1700000000 +0545") == Ident(
        b"Ada B. Author", b"ada@example.com", 1700000000, b"+0545"
    )


def test_parse_ident_negative_offset_and_empty_name() -> None:
    assert parse_ident(b" <x@y> 5 -1200") == Ident(b"", b"x@y", 5, b"-1200")


@pytest.mark.parametrize("value", [b"no email here", b"Name <e> notanumber +0000", b"Name <e>"])
def test_parse_ident_rejects_malformed(value: bytes) -> None:
    with pytest.raises(GitError):
        parse_ident(value)


def test_parse_commit_handles_continuation_headers() -> None:
    data = (
        b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\n"
        b"parent 1111111111111111111111111111111111111111\n"
        b"parent 2222222222222222222222222222222222222222\n"
        b"author A <a@x> 10 +0100\n"
        b"committer C <c@x> 20 -0300\n"
        b"encoding ISO-8859-1\n"
        b"gpgsig -----BEGIN PGP SIGNATURE-----\n"
        b" \n"
        b" abc\n"
        b" -----END PGP SIGNATURE-----\n"
        b"\n"
        b"subject\n\nbody\n"
    )
    commit = parse_commit(data)
    assert commit.tree == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    assert commit.parents == ("1" * 40, "2" * 40)
    assert commit.author == Ident(b"A", b"a@x", 10, b"+0100")
    assert commit.committer == Ident(b"C", b"c@x", 20, b"-0300")
    assert commit.encoding == b"ISO-8859-1"
    assert commit.message == b"subject\n\nbody\n"


def test_parse_tag() -> None:
    data = b"object " + b"a" * 40 + b"\ntype commit\ntag v1\ntagger T <t@x> 30 +0000\n\nnotes\n"
    tag = parse_tag(data)
    assert (tag.object, tag.type, tag.name) == ("a" * 40, "commit", b"v1")
    assert tag.tagger == Ident(b"T", b"t@x", 30, b"+0000")
    assert tag.message == b"notes\n"


def test_parse_tag_without_tagger() -> None:
    data = b"object " + b"a" * 40 + b"\ntype commit\ntag v1\n\nnotes\n"
    assert parse_tag(data).tagger is None


def test_cat_file_reads_objects_and_reports_missing(source: RepoBuilder) -> None:
    oid = source.commit({"a.txt": "alpha\n"})
    with CatFile(source.path) as cat:
        kind, data = cat.read(oid)
        assert kind == "commit"
        assert parse_commit(data).message == b"commit\n"
        with pytest.raises(GitError, match="missing"):
            cat.read("0" * 40)


def test_all_objects_lists_every_object(source: RepoBuilder) -> None:
    source.commit({"dir/a.txt": "alpha\n"})
    kinds = sorted(kind for _, kind, _ in all_objects(source.path))
    assert kinds == ["blob", "commit", "tree", "tree"]
