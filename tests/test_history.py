from collections.abc import Callable

import pytest

from revisionist import history
from revisionist.fakerepo.builder import File, RepoBuilder
from revisionist.gitio import Ident
from revisionist.history import Change, HistoryError


def test_commits_are_listed_parents_first_with_metadata(source: RepoBuilder) -> None:
    root = source.commit({"a.txt": "a\n"}, message="root\n", when="2024-03-01T10:00:00+01:00")
    source.create_branch("side")
    side = source.commit({"b.txt": "b\n"}, branch="side", when=1_709_300_000)
    main = source.commit({"a.txt": "a2\n"}, when=1_709_310_000, author_when=1_709_200_000)
    merge = source.merge("side", when=1_709_320_000)

    result = history.read(source.path, "main")

    order = [c.oid for c in result.commits]
    assert set(order) == {root, side, main, merge}
    for commit in result.commits:
        assert all(order.index(p) < order.index(commit.oid) for p in commit.parents)
    by_oid = {c.oid: c for c in result.commits}
    assert by_oid[merge].parents == (main, side)
    assert by_oid[root].committer.offset == b"+0100"
    assert by_oid[main].author.timestamp == 1_709_200_000
    assert by_oid[main].committer.timestamp == 1_709_310_000
    assert by_oid[root].message == b"root\n"
    assert result.tip == merge
    assert result.ref == "refs/heads/main"


def test_changes_are_relative_to_first_parent(source: RepoBuilder) -> None:
    root = source.commit({"a.txt": "a\n", "dir/b.sh": File(b"b\n", "100755")})
    second = source.commit({"a.txt": "a2\n", "dir/b.sh": None, "c.txt": "c\n"})
    source.create_branch("side", at=root)
    source.commit({"side.txt": "s\n"}, branch="side")
    merge = source.merge("side")
    by_oid = {c.oid: c for c in history.read(source.path, "main").commits}

    assert {(c.status, c.path, c.mode) for c in by_oid[root].changes} == {
        ("A", b"a.txt", "100644"),
        ("A", b"dir/b.sh", "100755"),
    }
    changes = {c.path: c for c in by_oid[second].changes}
    assert changes[b"a.txt"].status == "M"
    assert changes[b"c.txt"].status == "A"
    deleted = changes[b"dir/b.sh"]
    assert (deleted.status, deleted.mode) == ("D", "100755")
    assert deleted.blob == source.tree_of(root)[b"dir/b.sh"][2]
    assert [(c.status, c.path) for c in by_oid[merge].changes] == [("A", b"side.txt")]


def test_changes_keep_raw_path_bytes(source: RepoBuilder) -> None:
    oid = source.commit({b"odd\nname\xe9.txt": "x\n"})
    commit = history.read(source.path, "main").commits[0]
    assert commit.oid == oid
    assert commit.changes == (
        Change("A", b"odd\nname\xe9.txt", "100644", source.tree_of(oid)[b"odd\nname\xe9.txt"][2]),
    )


def test_tags_merged_into_branch(source: RepoBuilder) -> None:
    first = source.commit({"a.txt": "a\n"})
    tag_oid = source.tag("v1", message="release\n", when=(1_709_000_000, "+0200"))
    source.tag("light")
    source.create_branch("other")
    other = source.commit({"o.txt": "o\n"}, branch="other")
    source.tag("elsewhere", other, message="not on main\n")

    tags = {t.name: t for t in history.read(source.path, "main").tags}

    assert set(tags) == {"v1", "light"}
    assert (tags["v1"].oid, tags["v1"].target, tags["v1"].message) == (tag_oid, first, b"release\n")
    assert tags["v1"].tagger == Ident(b"Ada Author", b"ada@example.com", 1_709_000_000, b"+0200")
    assert (tags["light"].oid, tags["light"].target, tags["light"].tagger) == (first, first, None)


def test_tags_on_non_commits_are_ignored(source: RepoBuilder) -> None:
    oid = source.commit({"a.txt": "a\n"})
    tree = source.git("rev-parse", f"{oid}^{{tree}}").strip().decode()
    body = f"object {tree}\ntype tree\ntag t\ntagger T <t@x> 1 +0000\n\nm\n".encode()
    source.git("update-ref", "refs/tags/t", source.git("mktag", input=body).strip().decode())
    source.git("update-ref", "refs/tags/t2", tree)
    assert history.read(source.path, "main").tags == ()


def test_nested_tag_is_rejected(source: RepoBuilder) -> None:
    source.commit({"a.txt": "a\n"})
    inner = source.tag("inner", message="inner\n")
    body = f"object {inner}\ntype tag\ntag outer\ntagger T <t@x> 1 +0000\n\nm\n".encode()
    source.git("update-ref", "refs/tags/outer", source.git("mktag", input=body).strip().decode())
    with pytest.raises(HistoryError, match="outer points at a tag"):
        history.read(source.path, "main")


def test_default_branch_is_head(make_repo: Callable[..., RepoBuilder]) -> None:
    repo = make_repo(branch="trunk")
    repo.commit({"a.txt": "a\n"})
    assert history.read(repo.path, None).branch == "trunk"


def test_bare_source(make_repo: Callable[..., RepoBuilder]) -> None:
    repo = make_repo(bare=True)
    oid = repo.commit({"a.txt": "a\n"})
    assert history.read(repo.path, "main").tip == oid


def test_detached_head_needs_explicit_branch(source: RepoBuilder) -> None:
    oid = source.commit({"a.txt": "a\n"})
    source.git("update-ref", "--no-deref", "HEAD", oid)
    with pytest.raises(HistoryError, match="detached"):
        history.read(source.path, None)
    assert history.read(source.path, "main").tip == oid


def test_missing_branch(source: RepoBuilder) -> None:
    source.commit({"a.txt": "a\n"})
    with pytest.raises(HistoryError, match="branch nope not found"):
        history.read(source.path, "nope")


def test_not_a_repository(tmp_path) -> None:
    with pytest.raises(HistoryError, match="not a git repository"):
        history.read(tmp_path, "main")


def test_sha256_is_rejected(make_repo: Callable[..., RepoBuilder]) -> None:
    repo = make_repo(object_format="sha256")
    repo.commit({"a.txt": "a\n"})
    with pytest.raises(HistoryError, match="sha256"):
        history.read(repo.path, "main")
