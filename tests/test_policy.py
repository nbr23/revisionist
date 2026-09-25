from datetime import date, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from revisionist.policy import DAYS, Policy, PolicyError, build


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def spans(policy: Policy, day: date) -> list[tuple[str, str]]:
    return [
        (policy.local(start).isoformat(), policy.local(end - 1).isoformat())
        for start, end in policy.intervals(day)
    ]


def test_outside_mode_windows_and_boundaries() -> None:
    policy = build("Europe/Paris", "outside", active_hours=["08:00", "23:30"])
    assert spans(policy, date(2024, 1, 2)) == [
        ("2024-01-02T08:00:00+01:00", "2024-01-02T08:59:59+01:00"),
        ("2024-01-02T18:00:00+01:00", "2024-01-02T23:29:59+01:00"),
    ]
    allowed = {
        "07:59:59": False,
        "08:00:00": True,
        "08:59:59": True,
        "09:00:00": False,
        "17:59:59": False,
        "18:00:00": True,
        "23:29:59": True,
        "23:30:00": False,
    }
    for clock, expected in allowed.items():
        assert policy.is_allowed(at(f"2024-01-02T{clock}+01:00")) is expected, clock


def test_outside_mode_allows_whole_active_hours_on_non_business_days() -> None:
    policy = build("Europe/Paris", "outside", active_hours=["08:00", "23:30"])
    assert spans(policy, date(2024, 1, 6)) == [
        ("2024-01-06T08:00:00+01:00", "2024-01-06T23:29:59+01:00")
    ]


def test_inside_mode_defaults_to_business_days() -> None:
    policy = build("Europe/Paris", "inside")
    assert policy.allowed_days == frozenset(range(5))
    assert spans(policy, date(2024, 1, 5)) == [
        ("2024-01-05T09:00:00+01:00", "2024-01-05T17:59:59+01:00")
    ]
    assert policy.intervals(date(2024, 1, 6)) == ()


def test_allowed_days_and_week_boundaries() -> None:
    policy = build("Europe/Paris", "outside", allowed_days=["sat", "sun"])
    assert policy.intervals(date(2024, 1, 5)) == ()
    assert spans(policy, date(2024, 1, 7)) == [
        ("2024-01-07T00:00:00+01:00", "2024-01-07T23:59:59+01:00")
    ]
    assert policy.is_allowed(at("2024-01-07T23:59:59+01:00"))
    assert not policy.is_allowed(at("2024-01-08T00:00:00+01:00"))
    assert not policy.is_allowed(at("2024-01-05T23:59:59+01:00"))


def test_24_00_end_covers_the_last_second_of_the_day() -> None:
    policy = build("Europe/Paris", "outside", active_hours=["18:00", "24:00"])
    assert spans(policy, date(2024, 1, 2)) == [
        ("2024-01-02T18:00:00+01:00", "2024-01-02T23:59:59+01:00")
    ]
    assert not policy.is_allowed(at("2024-01-03T00:00:00+01:00"))


def test_dst_gap_shortens_the_window() -> None:
    policy = build("Europe/Paris", "outside", active_hours=["01:00", "04:00"])
    assert spans(policy, date(2024, 3, 31)) == [
        ("2024-03-31T01:00:00+01:00", "2024-03-31T03:59:59+02:00")
    ]
    ((start, end),) = policy.intervals(date(2024, 3, 31))
    assert end - start == 2 * 3600


def test_dst_overlap_lengthens_the_window() -> None:
    policy = build("Europe/Paris", "outside", active_hours=["01:00", "04:00"])
    ((start, end),) = policy.intervals(date(2024, 10, 27))
    assert end - start == 4 * 3600
    assert policy.is_allowed(at("2024-10-27T02:30:00+02:00"))
    assert policy.is_allowed(at("2024-10-27T02:30:00+01:00"))


@pytest.mark.parametrize(
    ("zone", "offset", "suffix"),
    [
        ("Asia/Kathmandu", b"+0545", "+05:45"),
        ("Pacific/Kiritimati", b"+1400", "+14:00"),
        ("Etc/GMT+12", b"-1200", "-12:00"),
    ],
)
def test_unusual_offsets(zone: str, offset: bytes, suffix: str) -> None:
    policy = build(zone, "inside")
    assert spans(policy, date(2024, 1, 2)) == [
        (f"2024-01-02T09:00:00{suffix}", f"2024-01-02T17:59:59{suffix}")
    ]
    assert policy.zone_offset(at(f"2024-01-02T12:00:00{suffix}")) == offset


def test_skipped_day_has_no_allowed_time() -> None:
    policy = build("Pacific/Apia", "outside")
    assert policy.intervals(date(2011, 12, 30)) == ()
    assert spans(policy, date(2011, 12, 31)) == [
        ("2011-12-31T00:00:00+14:00", "2011-12-31T23:59:59+14:00")
    ]


def test_pre_1970_with_sub_minute_offsets() -> None:
    policy = build("Europe/Paris", "inside")
    assert spans(policy, date(1900, 1, 2)) == [
        ("1900-01-02T09:00:00+00:09:21", "1900-01-02T17:59:59+00:09:21")
    ]
    assert policy.zone_offset(at("1900-01-02T12:00:00+00:09:21")) == b"+0009"
    new_york = build("America/New_York", "inside")
    assert new_york.zone_offset(at("1880-01-02T12:00:00-04:56:02")) == b"-0456"
    assert new_york.is_allowed(at("1965-06-01T10:00:00-04:00"))


def test_nearest_allowed_helpers() -> None:
    policy = build("Europe/Paris", "inside")
    friday_close = at("2024-01-05T17:59:59+01:00")
    monday_open = at("2024-01-08T09:00:00+01:00")
    saturday = at("2024-01-06T12:00:00+01:00")
    assert policy.first_allowed(saturday, monday_open + 10) == monday_open
    assert policy.first_allowed(saturday, monday_open - 1) is None
    assert policy.last_allowed(friday_close - 5, saturday) == friday_close
    assert policy.containing(friday_close) == (at("2024-01-05T09:00:00+01:00"), friday_close + 1)
    assert policy.containing(saturday) is None


ZONES = [
    "Europe/Paris",
    "America/New_York",
    "Asia/Kathmandu",
    "Australia/Lord_Howe",
    "Pacific/Apia",
]
TRANSITIONS = [
    at("2024-03-31T01:00:00+00:00"),
    at("2024-10-27T01:00:00+00:00"),
    at("2024-04-06T15:00:00+00:00"),
    at("2011-12-30T10:00:00+00:00"),
    at("1911-03-11T00:00:00+00:00"),
]
clocks = st.integers(0, 96).map(lambda q: f"{q * 15 // 60:02d}:{q * 15 % 60:02d}")
instants = st.integers(-2_500_000_000, 2_500_000_000) | st.builds(
    lambda base, delta: base + delta,
    st.sampled_from(TRANSITIONS),
    st.integers(-3 * 86400, 3 * 86400),
)


@given(
    zone=st.sampled_from(ZONES),
    mode=st.sampled_from(["inside", "outside"]),
    business=st.tuples(clocks, clocks),
    active=st.tuples(clocks, clocks),
    days=st.lists(st.sampled_from(DAYS), unique=True),
    ts=instants,
)
def test_is_allowed_matches_intervals(
    zone: str,
    mode: str,
    business: tuple[str, str],
    active: tuple[str, str],
    days: list[str],
    ts: int,
) -> None:
    try:
        policy = build(zone, mode, business_days=days, business_hours=business, active_hours=active)
    except PolicyError:
        return
    inside = any(start <= ts < end for start, end in policy.intervals(policy.local_date(ts)))
    assert policy.is_allowed(ts) == inside
