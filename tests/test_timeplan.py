import os
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime
from itertools import pairwise

from hypothesis import assume, given
from hypothesis import strategies as st

from revisionist.gitio import Ident
from revisionist.history import Commit, Tag
from revisionist.policy import DAYS, Policy, PolicyError, build
from revisionist.timeplan import Stamp, TimePlan, plan

PARIS_EVENINGS = {"zone": "Europe/Paris", "mode": "outside", "active_hours": ["07:00", "23:30"]}


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def oid(index: int) -> str:
    return f"{index:040x}"


def ident(ts: int, offset: bytes = b"+0100") -> Ident:
    return Ident(b"Ada", b"ada@example.com", ts, offset)


def commit(
    index: int,
    when: int,
    parents: Sequence[int] = (),
    authored: int | None = None,
    offset: bytes = b"+0100",
) -> Commit:
    return Commit(
        oid=oid(index),
        parents=tuple(oid(p) for p in parents),
        author=ident(when if authored is None else authored, offset),
        committer=ident(when, offset),
        message=b"",
        changes=(),
    )


def chain(*whens: str) -> list[Commit]:
    return [commit(i, at(w), [i - 1] if i else []) for i, w in enumerate(whens)]


def tag(name: str, target: Commit, when: int) -> Tag:
    return Tag(f"refs/tags/{name}", oid(10_000 + len(name)), target.oid, ident(when), b"m\n")


def committed(result: TimePlan, commits: Sequence[Commit]) -> list[int]:
    return [result.commits[c.oid].committer.timestamp for c in commits]


def local(policy: Policy, ts: int) -> str:
    return policy.local(ts).isoformat()


def cap_of(commits: Sequence[Commit], tags: Sequence[Tag]) -> int:
    return max(
        [c.author.timestamp for c in commits]
        + [c.committer.timestamp for c in commits]
        + [t.tagger.timestamp for t in tags if t.tagger]
    )


def assert_constraints(
    commits: Sequence[Commit], tags: Sequence[Tag], policy: Policy, result: TimePlan
) -> None:
    cap = cap_of(commits, tags)
    times: dict[str, int] = {}
    previous = None
    for c in commits:
        author = result.commits[c.oid].author.timestamp
        when = result.commits[c.oid].committer.timestamp
        assert policy.is_allowed(author) and policy.is_allowed(when)
        assert author <= when <= cap
        assert previous is None or when >= previous
        assert all(when >= times[p] for p in c.parents)
        previous = times[c.oid] = when
    for t in tags:
        if t.tagger:
            stamp = result.tags[os.fsencode(t.name)]
            assert policy.is_allowed(stamp.timestamp)
            assert times[t.target] <= stamp.timestamp <= cap


def apply(
    commits: Sequence[Commit], tags: Sequence[Tag], result: TimePlan
) -> tuple[list[Commit], list[Tag]]:
    def moved(who: Ident, stamp: Stamp) -> Ident:
        return replace(who, timestamp=stamp.timestamp, offset=stamp.offset)

    new_commits = [
        replace(
            c,
            author=moved(c.author, result.commits[c.oid].author),
            committer=moved(c.committer, result.commits[c.oid].committer),
        )
        for c in commits
    ]
    new_tags = [
        replace(t, tagger=moved(t.tagger, result.tags[os.fsencode(t.name)])) if t.tagger else t
        for t in tags
    ]
    return new_commits, new_tags


def unchanged(commits: Sequence[Commit], tags: Sequence[Tag], result: TimePlan) -> bool:
    return apply(commits, tags, result) == (list(commits), list(tags))


def test_compliant_history_is_unchanged() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain("2024-01-02T07:30:00+01:00", "2024-01-02T19:00:00+01:00")
    commits.append(commit(2, at("2024-01-06T12:00:00+01:00"), [1], at("2024-01-03T20:00:00+01:00")))
    tags = [tag("v1", commits[2], at("2024-01-06T13:00:00+01:00"))]
    result = plan(commits, tags, policy)
    assert unchanged(commits, tags, result)


def test_business_hours_commits_stay_on_their_day_between_anchors() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain(
        "2024-01-02T07:30:00+01:00",
        "2024-01-02T10:00:00+01:00",
        "2024-01-02T11:30:00+01:00",
        "2024-01-02T14:00:00+01:00",
        "2024-01-02T19:00:00+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    times = committed(result, commits)
    assert times[0] == commits[0].committer.timestamp
    assert times[4] == commits[4].committer.timestamp
    assert [local(policy, t) for t in times[1:4]] == [
        "2024-01-02T08:02:37+01:00",
        "2024-01-02T08:22:11+01:00",
        "2024-01-02T08:54:47+01:00",
    ]


def test_run_squeezed_between_anchors_shares_their_seconds() -> None:
    policy = build("Europe/Paris", "inside", business_hours=["09:00", "09:01"])
    commits = chain(
        "2024-01-02T09:00:10+01:00",
        "2024-01-02T08:00:00+01:00",
        "2024-01-02T08:30:00+01:00",
        "2024-01-02T09:00:11+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    assert [local(policy, t) for t in committed(result, commits)] == [
        "2024-01-02T09:00:10+01:00",
        "2024-01-02T09:00:10+01:00",
        "2024-01-02T09:00:11+01:00",
        "2024-01-02T09:00:11+01:00",
    ]


def test_day_without_allowed_time_spills_to_the_previous_allowed_day() -> None:
    policy = build("Europe/Paris", "inside")
    commits = chain(
        "2024-01-03T10:00:00+01:00",
        "2024-01-06T11:00:00+01:00",
        "2024-01-06T12:00:00+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    times = committed(result, commits)
    assert times[0] == commits[0].committer.timestamp
    assert [policy.local_date(t) for t in times[1:]] == [date(2024, 1, 5)] * 2


def test_first_commit_spills_forward() -> None:
    policy = build("Europe/Paris", "inside")
    commits = chain(
        "2024-01-06T10:00:00+01:00",
        "2024-01-08T10:00:00+01:00",
        "2024-01-08T11:00:00+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    times = committed(result, commits)
    assert at("2024-01-08T09:00:00+01:00") <= times[0] < at("2024-01-08T10:00:00+01:00")
    assert times[1:] == [c.committer.timestamp for c in commits[1:]]


def test_weekend_only_history_spills_to_the_friday_before() -> None:
    policy = build("Europe/Paris", "inside")
    commits = chain("2024-01-06T10:00:00+01:00", "2024-01-07T11:00:00+01:00")
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    assert [policy.local_date(t) for t in committed(result, commits)] == [date(2024, 1, 5)] * 2


def test_last_commit_is_the_cap() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain("2024-01-02T07:30:00+01:00", "2024-01-02T12:00:00+01:00")
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    assert policy.local_date(committed(result, commits)[1]) == date(2024, 1, 2)


def test_cap_right_after_the_window_opens_moves_earlier_commits_back() -> None:
    policy = build("Europe/Paris", "inside")
    commits = chain(
        "2024-01-02T07:00:00+01:00",
        "2024-01-02T07:30:00+01:00",
        "2024-01-02T08:00:00+01:00",
        "2024-01-02T09:00:02+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    assert [local(policy, t) for t in committed(result, commits)] == [
        "2024-01-01T13:30:00+01:00",
        "2024-01-02T09:00:00+01:00",
        "2024-01-02T09:00:01+01:00",
        "2024-01-02T09:00:02+01:00",
    ]


def test_equal_timestamps_in_allowed_time_are_kept() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain(
        "2024-01-02T07:15:00+01:00",
        "2024-01-02T18:40:00+01:00",
        "2024-01-02T20:00:00+01:00",
        "2024-01-02T20:00:00+01:00",
        "2024-01-02T20:00:01+01:00",
        "2024-01-02T20:00:01+01:00",
        "2024-01-02T22:10:00+01:00",
    )
    assert unchanged(commits, [], plan(commits, [], policy))


def test_moved_commits_with_equal_timestamps_stay_together() -> None:
    policy = build(**PARIS_EVENINGS, jitter="10m", seed=1)
    commits = chain(
        "2024-01-02T07:30:00+01:00",
        "2024-01-02T12:00:00+01:00",
        "2024-01-02T12:00:00+01:00",
        "2024-01-02T12:00:00+01:00",
        "2024-01-02T14:00:00+01:00",
        "2024-01-02T19:00:00+01:00",
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    times = committed(result, commits)
    assert times[1] == times[2] == times[3] < times[4]
    assert times[1] != commits[1].committer.timestamp


def test_child_older_than_its_parent() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain("2024-01-02T20:00:00+01:00", "2024-01-02T19:00:00+01:00")
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    times = committed(result, commits)
    assert times[1] == commits[1].committer.timestamp
    assert policy.local_date(times[0]) == date(2024, 1, 2)


def test_author_dates() -> None:
    policy = build(**PARIS_EVENINGS)
    evening = at("2024-01-02T20:00:00+01:00")
    commits = [
        commit(0, at("2024-01-01T12:00:00+01:00")),
        commit(1, evening, [0], at("2024-01-01T20:00:00+01:00")),
        commit(2, evening + 60, [1], at("2024-01-01T12:00:00+01:00")),
        commit(3, evening + 120, [2], evening + 3600),
    ]
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    authors = [result.commits[c.oid].author.timestamp for c in commits]
    assert authors[0] == result.commits[commits[0].oid].committer.timestamp
    assert authors[1] == commits[1].author.timestamp
    assert local(policy, authors[2]) == "2024-01-01T08:59:59+01:00"
    assert authors[3] == evening + 120


def test_tagger_dates() -> None:
    policy = build(**PARIS_EVENINGS)
    commits = chain("2024-01-02T19:00:00+01:00", "2024-01-03T19:00:00+01:00")
    tags = [
        tag("early", commits[0], at("2024-01-02T18:30:00+01:00")),
        tag("busy", commits[0], at("2024-01-03T10:00:00+01:00")),
        tag("fine", commits[1], at("2024-01-03T21:00:00+01:00")),
    ]
    result = plan(commits, tags, policy)
    assert_constraints(commits, tags, policy, result)
    stamps = {
        name: local(policy, result.tags[name.encode()].timestamp)
        for name in ("early", "busy", "fine")
    }
    assert stamps == {
        "early": "2024-01-02T19:00:00+01:00",
        "busy": "2024-01-03T08:59:59+01:00",
        "fine": "2024-01-03T21:00:00+01:00",
    }


def test_pre_1970_dates() -> None:
    policy = build("America/New_York", "outside")
    commits = chain(
        "1965-06-01T08:00:00-04:00", "1965-06-01T12:00:00-04:00", "1965-06-01T20:00:00-04:00"
    )
    result = plan(commits, [], policy)
    assert_constraints(commits, [], policy, result)
    assert all(policy.local_date(t) == date(1965, 6, 1) for t in committed(result, commits))
    assert committed(result, commits)[1] < 0


def test_offset_modes() -> None:
    commits = [commit(0, at("2024-01-02T20:00:00+01:00"), offset=b"+0545")]
    offsets = {
        mode: plan(commits, [], build(**PARIS_EVENINGS, offset=mode)).commits[oid(0)]
        for mode in ("keep", "zone", "-0200")
    }
    assert {mode: (d.author.offset, d.committer.offset) for mode, d in offsets.items()} == {
        "keep": (b"+0545", b"+0545"),
        "zone": (b"+0100", b"+0100"),
        "-0200": (b"-0200", b"-0200"),
    }
    assert len({d.committer.timestamp for d in offsets.values()}) == 1


def test_jitter_is_seeded_and_leaves_compliant_commits_alone() -> None:
    commits = chain(
        "2024-01-02T07:30:00+01:00", "2024-01-02T12:00:00+01:00", "2024-01-02T19:00:00+01:00"
    )
    seeded = [plan(commits, [], build(**PARIS_EVENINGS, jitter="10m", seed=s)) for s in (1, 1, 2)]
    assert seeded[0] == seeded[1]
    assert committed(seeded[0], commits)[1] != committed(seeded[2], commits)[1]
    for result in seeded:
        assert_constraints(commits, [], build(**PARIS_EVENINGS), result)
        times = committed(result, commits)
        assert (times[0], times[2]) == (
            commits[0].committer.timestamp,
            commits[2].committer.timestamp,
        )


ZONES = [
    "Europe/Paris",
    "America/New_York",
    "Asia/Kathmandu",
    "Pacific/Kiritimati",
    "Etc/GMT+12",
    "Australia/Lord_Howe",
    "UTC",
]
clocks = st.integers(0, 96).map(lambda q: f"{q * 15 // 60:02d}:{q * 15 % 60:02d}")
day_lists = st.none() | st.lists(st.sampled_from(DAYS), unique=True)


@st.composite
def policies(draw: st.DrawFn) -> Policy:
    try:
        return build(
            zone=draw(st.sampled_from(ZONES)),
            mode=draw(st.sampled_from(["inside", "outside"])),
            business_days=draw(day_lists),
            business_hours=draw(st.none() | st.lists(clocks, min_size=2, max_size=2)),
            active_hours=draw(st.none() | st.lists(clocks, min_size=2, max_size=2)),
            allowed_days=draw(day_lists),
            jitter=draw(st.sampled_from(["0s", "90s", "10m", "2h"])),
            seed=draw(st.integers(0, 3)),
            offset=draw(st.sampled_from(["keep", "zone", "+0530"])),
        )
    except PolicyError:
        assume(False)
        raise


@st.composite
def histories(draw: st.DrawFn) -> tuple[list[Commit], list[Tag]]:
    size = draw(st.integers(1, 25))
    when = draw(st.integers(-300_000_000, 2_000_000_000))
    commits: list[Commit] = []
    for index in range(size):
        when += draw(st.sampled_from([0, 1, 60]) | st.integers(-4 * 3600, 3 * 86400))
        parents = (
            {index - 1, *draw(st.lists(st.integers(0, index - 1), max_size=1))} if index else set()
        )
        drift = draw(st.sampled_from([0, 0]) | st.integers(-10 * 86400, 2 * 3600))
        offset = draw(st.sampled_from([b"+0000", b"+0545", b"-1200", b"+1400"]))
        commits.append(commit(index, when, sorted(parents), when + drift, offset))
    tags = [
        Tag(
            f"refs/tags/t{n}",
            oid(10_000 + n),
            commits[k].oid,
            ident(commits[k].committer.timestamp + d),
            b"",
        )
        for n, (k, d) in enumerate(
            draw(
                st.lists(
                    st.tuples(st.integers(0, size - 1), st.integers(-3600, 10 * 86400)), max_size=3
                )
            )
        )
    ]
    return commits, tags


@given(histories(), policies())
def test_plan_satisfies_every_constraint(
    history: tuple[list[Commit], list[Tag]], policy: Policy
) -> None:
    commits, tags = history
    result = plan(commits, tags, policy)
    assert_constraints(commits, tags, policy, result)
    for a, b in pairwise(commits):
        if a.committer.timestamp == b.committer.timestamp:
            assert (
                result.commits[a.oid].committer.timestamp
                == result.commits[b.oid].committer.timestamp
            )


@given(histories(), policies())
def test_planning_is_deterministic_and_idempotent(
    history: tuple[list[Commit], list[Tag]], policy: Policy
) -> None:
    commits, tags = history
    first = plan(commits, tags, policy)
    assert plan(commits, tags, policy) == first
    again_commits, again_tags = apply(commits, tags, first)
    assert plan(again_commits, again_tags, policy) == first


@given(histories(), policies())
def test_dates_stay_on_their_day_unless_spilled(
    history: tuple[list[Commit], list[Tag]], policy: Policy
) -> None:
    commits, tags = history
    result = plan(commits, tags, policy)
    cap = cap_of(commits, tags)
    latest = None
    for c in commits:
        day = policy.local_date(c.committer.timestamp)
        latest = day if latest is None else max(latest, day)
        room = sum(max(0, min(end, cap + 1) - start) for start, end in policy.intervals(day))
        if day == latest and room >= len(commits):
            assert policy.local_date(result.commits[c.oid].committer.timestamp) == day
