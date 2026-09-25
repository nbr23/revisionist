import json
import stat
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from revisionist.gitio import Ident
from revisionist.history import Commit, History
from revisionist.paths import DroppedPath
from revisionist.review import (
    Entry,
    ReviewError,
    flag,
    load,
    normalize,
    parse,
    render,
    save,
    shown,
)
from revisionist.scrub import RuleSet, literal_rule

A, B, C = "a" * 40, "b" * 40, "c" * 40


def commit(oid: str, message: bytes, encoding: bytes | None = None) -> Commit:
    who = Ident(b"Ada", b"ada@example.com", 0, b"+0000")
    return Commit(oid, (), who, who, message, (), encoding)


def history(*commits: Commit) -> History:
    return History(Path("/nowhere"), "main", commits[-1].oid, commits, ())


def test_render_and_parse_round_trip() -> None:
    entries = [
        Entry(A, ("dropped: notes/plan.md (pattern)",), "Subject\n\n# not a comment\n"),
        Entry(B, (), "@@@ commit " + C + "\n\\@@@ twice\n"),
    ]
    text = render(entries)
    assert "\\@@@ commit " + C in text
    assert "\\\\@@@ twice" in text
    assert parse(text, {A, B}) == {A: entries[0].message, B: entries[1].message}


fragments = st.sampled_from(["@@@", "@@@ commit ", "\\", "#", "\n", " ", "\r"]) | st.text(
    st.characters(blacklist_categories=("Cs",)), max_size=5
)
messages = st.lists(fragments, max_size=12).map("".join)


@given(st.lists(messages, min_size=1, max_size=4))
def test_round_trip_property(texts: list[str]) -> None:
    oids = [f"{index:040x}" for index in range(len(texts))]
    entries = [Entry(oid, ("info",), text) for oid, text in zip(oids, texts) if normalize(text)]
    expected = {entry.oid: normalize(entry.message) for entry in entries}
    assert parse(render(entries), set(oids)) == expected


def test_preamble_info_lines_and_deleted_blocks_are_ignored() -> None:
    text = f"# anything\n@@@ not a header\n@@@ commit {A}\n@@@ info\n\n\nKept\n\n"
    assert parse(text, {A, B}) == {A: "Kept\n"}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("@@@ commit xyz\nm\n", "expected '@@@ commit <sha>'"),
        (f"@@@ commit {C}\nm\n", f"commit {C} was not offered"),
        (f"@@@ commit {A}\nm\n@@@ commit {A}\nn\n", f"commit {A} appears twice"),
        (f"@@@ commit {A}\n@@@ info\n\n  \n", f"commit {A}: the message is empty"),
    ],
)
def test_parse_errors(text: str, message: str) -> None:
    with pytest.raises(ReviewError, match=message):
        parse(text, {A, B})


def test_normalize() -> None:
    assert normalize("\n\n  Subject  \n\nbody\r\n \n\n") == "  Subject  \n\nbody\r\n"
    assert normalize(" \n\n") == ""


def test_flags_rank_mentions_first_and_match_whole_words() -> None:
    commits = history(
        commit(A, b"touch the notes\n"),
        commit(B, b"see TODO.md.\n"),
        commit(C, b"mention myTODO.md and src/plan.md\n"),
    )
    dropped = {A: (DroppedPath(b"TODO.md", "pattern"), DroppedPath(b"notes/plan.md", "content"))}
    flags = flag(commits, {A: A, B: B, C: C}, dropped, {}, {B: None})
    assert [(f.oid, f.mentions, f.reviewed) for f in flags] == [
        (B, (b"TODO.md",), True),
        (C, (b"plan.md",), False),
        (A, (), False),
    ]


def test_flags_skip_pruned_and_untouched_commits() -> None:
    commits = history(commit(A, b"a\n"), commit(B, b"b\n"), commit(C, b"c\n"))
    flags = flag(
        commits, {A: None, B: B, C: C}, {A: (DroppedPath(b"x", "pattern"),)}, {C: (b"s",)}, {}
    )
    assert [f.oid for f in flags] == [C]


def test_shown_message_is_decoded_and_scrubbed() -> None:
    rules = RuleSet((literal_rule("secret", b"hunter2", b"***"),))
    latin = commit(A, "caf\xe9 hunter2\n".encode("latin-1"), b"ISO-8859-1")
    assert shown(latin, rules) == "café ***\n"
    assert shown(commit(A, b"\xff bad\n", b"no-such-codec"), None) == "� bad\n"


def test_overrides_round_trip_privately(tmp_path: Path) -> None:
    path = tmp_path / "messages.json"
    assert load(path) == {}
    save(path, {B: "New message\n", A: None})
    assert load(path) == {A: None, B: "New message\n"}
    assert json.loads(path.read_text()) == {A: {"message": None}, B: {"message": "New message\n"}}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["messages.json"]


@pytest.mark.parametrize(
    "content",
    [
        '["x"]',
        '{"abc": {"message": null}}',
        f'{{"{A}": {{"message": 1}}}}',
        f'{{"{A}": {{}}}}',
        "{",
    ],
)
def test_invalid_overrides_are_rejected(tmp_path: Path, content: str) -> None:
    path = tmp_path / "messages.json"
    path.write_text(content)
    with pytest.raises(ReviewError, match="messages.json"):
        load(path)
