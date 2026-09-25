import pytest

from revisionist.gitio import EMPTY_BLOB, Ident
from revisionist.history import Change, Commit
from revisionist.paths import (
    PatternError,
    compile_patterns,
    dropped_by_pattern,
    excluded_blobs,
)

CASES = [
    ("TODO.md", b"TODO.md", True),
    ("TODO.md", b"src/TODO.md", False),
    ("TODO.md", b"TODO.mdx", False),
    ("/TODO.md", b"TODO.md", True),
    ("**/TODO.md", b"TODO.md", True),
    ("**/TODO.md", b"a/b/TODO.md", True),
    ("notes", b"notes/a.md", True),
    ("notes", b"notes/sub/b.md", True),
    ("notes", b"notesx/a.md", False),
    ("notes", b"docs/notes/a.md", False),
    ("build/", b"build/out.bin", True),
    ("notes/**", b"notes/a/b.md", True),
    ("*.pem", b"key.pem", True),
    ("*.pem", b"dir/key.pem", False),
    ("**/*.pem", b"dir/sub/key.pem", True),
    ("src/*/secret.txt", b"src/a/secret.txt", True),
    ("src/*/secret.txt", b"src/a/b/secret.txt", False),
    ("a/**/b", b"a/b", True),
    ("a/**/b", b"a/x/y/b", True),
    ("a/**/b", b"a/x/y/bc", False),
    ("a**b", b"axyb", True),
    ("a**b", b"ax/yb", False),
    ("?.txt", b"a.txt", True),
    ("?.txt", b"ab.txt", False),
    ("[ab].txt", b"b.txt", True),
    ("[ab].txt", b"c.txt", False),
    ("[!ab].txt", b"c.txt", True),
    ("[!ab].txt", b"a.txt", False),
    ("[a-c]x", b"bx", True),
    ("a+b(1).txt", b"a+b(1).txt", True),
    ("a+b(1).txt", b"aab(1).txt", False),
    ("*.txt", b"new\nline.txt", True),
    ("**/*.txt", b"dir/latin\xe9.txt", True),
    ("ünï*", "ünïcode.txt".encode(), True),
]


@pytest.mark.parametrize(("pattern", "path", "expected"), CASES)
def test_glob_semantics(pattern: str, path: bytes, expected: bool) -> None:
    assert compile_patterns([pattern]).matches(path) is expected


def test_any_pattern_matches() -> None:
    matcher = compile_patterns(["TODO.md", "**/*.pem"])
    assert matcher.matches(b"TODO.md")
    assert matcher.matches(b"a/k.pem")
    assert not matcher.matches(b"a/TODO.md")


def test_empty_matcher_matches_nothing() -> None:
    matcher = compile_patterns([])
    assert matcher.patterns == ()
    assert not matcher.matches(b"anything")


@pytest.mark.parametrize("pattern", ["", "/", "a//b", "[abc"])
def test_invalid_patterns(pattern: str) -> None:
    with pytest.raises(PatternError):
        compile_patterns([pattern])


IDENT = Ident(b"A", b"a@x", 0, b"+0000")


def commit(oid: str, *changes: Change) -> Commit:
    return Commit(oid, (), IDENT, IDENT, b"m\n", changes)


def test_excluded_blobs_follow_matching_paths_only() -> None:
    commits = [
        commit(
            "c1",
            Change("A", b"TODO.md", "100644", "b1"),
            Change("A", b"keep.txt", "100644", "b2"),
            Change("A", b"empty/TODO.md", "100644", EMPTY_BLOB),
        ),
        commit(
            "c2",
            Change("M", b"TODO.md", "100755", "b3"),
            Change("A", b"TODO.md.link", "120000", "b4"),
            Change("A", b"lib/TODO.md", "160000", "c0ffee"),
        ),
        commit("c3", Change("D", b"TODO.md", "100644", "b3")),
    ]
    matcher = compile_patterns(["**/TODO.md", "*.link"])
    assert excluded_blobs(commits, matcher) == {"b1", "b3", "b4"}


def test_dropped_by_pattern_lists_every_change() -> None:
    commits = [
        commit("c1", Change("A", b"TODO.md", "100644", "b1"), Change("A", b"a", "100644", "b2")),
        commit("c2", Change("A", b"a", "100644", "b5")),
        commit("c3", Change("D", b"TODO.md", "100644", "b1")),
    ]
    assert dropped_by_pattern(commits, compile_patterns(["TODO.md"])) == {
        "c1": [b"TODO.md"],
        "c3": [b"TODO.md"],
    }
