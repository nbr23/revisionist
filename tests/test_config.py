from pathlib import Path

import pytest

from revisionist.config import ConfigError, ensure_outside, load
from revisionist.policy import Policy


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "conf" / "revisionist.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def test_minimal_config_resolves_paths_against_config_dir(tmp_path: Path) -> None:
    path = write(tmp_path, '[source]\nrepo = "../src"\n[output]\nrepo = "../out"\n')
    config = load(path)
    assert config.path == path
    assert config.source.repo == tmp_path / "src"
    assert config.source.branch is None
    assert config.output.repo == tmp_path / "out"


def test_branch_is_read(tmp_path: Path) -> None:
    path = write(tmp_path, '[source]\nrepo = "s"\nbranch = "dev"\n[output]\nrepo = "o"\n')
    assert load(path).source.branch == "dev"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[output]\nrepo = "o"\n', r"missing \[source\]"),
        ('[source]\nrepo = "s"\n', r"missing \[output\]"),
        ('[source]\nbranch = "x"\n[output]\nrepo = "o"\n', "missing source.repo"),
        ('[source]\nrepo = "s"\n[output]\nrepo = "o"\n[extra]\n', "unknown config key: extra"),
        ('[source]\nrepo = "s"\nbrnch = "x"\n[output]\nrepo = "o"\n', "source.brnch"),
        (
            '[source]\nrepo = "s"\nbranch = 1\n[output]\nrepo = "o"\n',
            "source.branch must be of type str",
        ),
        ('source = "s"\n[output]\nrepo = "o"\n', "source must be a table"),
        ('[source]\nrepo = "s"\n[output]\nrepo = "s"\n', "must differ"),
        ('[source]\nrepo = "s"\n[output]\nrepo = "s/nested"\n', "must not be inside source.repo"),
        ("[source\n", "revisionist.toml"),
    ],
)
def test_invalid_configs_are_rejected(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(write(tmp_path, text))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load(tmp_path / "nope.toml")


def test_ensure_outside(tmp_path: Path) -> None:
    ensure_outside(tmp_path / "report.json", tmp_path / "repo")
    with pytest.raises(ConfigError, match="must not be inside"):
        ensure_outside(tmp_path / "repo" / "report.json", tmp_path / "other", tmp_path / "repo")


BASE = '[source]\nrepo = "s"\n[output]\nrepo = "o"\n[time]\n'


def test_time_section_with_defaults(tmp_path: Path) -> None:
    text = BASE + 'zone = "Europe/Paris"\nmode = "inside"\njitter = "10m"\nseed = 3\n'
    assert load(write(tmp_path, text)).time == Policy(
        zone="Europe/Paris",
        mode="inside",
        business_days=frozenset(range(5)),
        business_hours=(9 * 3600, 18 * 3600),
        active_hours=(0, 24 * 3600),
        allowed_days=frozenset(range(5)),
        jitter=600,
        seed=3,
        offset="keep",
    )


def test_time_section_outside_mode(tmp_path: Path) -> None:
    text = BASE + (
        'zone = "UTC"\nmode = "outside"\nbusiness_days = []\nactive_hours = ["07:00", "24:00"]\n'
        'offset = "-0330"\n'
    )
    policy = load(write(tmp_path, text)).time
    assert policy is not None
    assert policy.allowed_days == frozenset(range(7))
    assert policy.business_days == frozenset()
    assert policy.active_hours == (7 * 3600, 24 * 3600)
    assert policy.offset == "-0330"


def test_config_without_time_section(tmp_path: Path) -> None:
    assert load(write(tmp_path, '[source]\nrepo = "s"\n[output]\nrepo = "o"\n')).time is None


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('zone = "Mars/Olympus"\nmode = "inside"', "unknown time zone 'Mars/Olympus'"),
        ('zone = "../zones"\nmode = "inside"', "unknown time zone"),
        ('zone = "UTC"\nmode = "sometimes"', "time.mode must be one of inside, outside"),
        ('zone = "UTC"', "missing time.mode"),
        ('mode = "inside"', "missing time.zone"),
        ('zone = "UTC"\nmode = "inside"\nbusiness_hours = ["18:00", "09:00"]', "start must be"),
        (
            'zone = "UTC"\nmode = "inside"\nactive_hours = ["24:00", "24:00"]',
            "only valid as an end",
        ),
        ('zone = "UTC"\nmode = "inside"\nactive_hours = ["9:00", "18:00"]', "invalid time '9:00'"),
        ('zone = "UTC"\nmode = "inside"\nactive_hours = ["09:60", "18:00"]', "invalid time"),
        ('zone = "UTC"\nmode = "inside"\nactive_hours = ["09:00"]', r"must be \[start, end\]"),
        ('zone = "UTC"\nmode = "inside"\nbusiness_days = ["monday"]', "unknown day 'monday'"),
        ('zone = "UTC"\nmode = "inside"\njitter = "10 minutes"', "invalid duration"),
        ('zone = "UTC"\nmode = "inside"\noffset = "+2460"', "invalid offset"),
        ('zone = "UTC"\nmode = "inside"\noffset = "local"', "invalid offset"),
        ('zone = "UTC"\nmode = "inside"\nbusiness_days = []', "allows no time on any day"),
        ('zone = "UTC"\nmode = "outside"\nallowed_days = []', "allows no time on any day"),
        ('zone = "UTC"\nmode = "inside"\nseed = "1"', "time.seed must be of type int"),
        ('zone = "UTC"\nmode = "inside"\nextra = 1', "unknown config key: time.extra"),
    ],
)
def test_invalid_time_sections_are_rejected(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(write(tmp_path, BASE + body + "\n"))


def test_messages_and_identity_sections(tmp_path: Path) -> None:
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "mailmap").write_text("A <a@x> <b@x>\n")
    text = (
        '[source]\nrepo = "../s"\n[output]\nrepo = "../o"\n'
        '[messages]\noverrides = "messages.json"\n[identity]\nmailmap = "mailmap"\n'
    )
    config = load(write(tmp_path, text))
    assert config.messages.overrides == tmp_path / "conf" / "messages.json"
    assert config.identity.mailmap == tmp_path / "conf" / "mailmap"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('[messages]\noverrides = "../s/messages.json"', "must be outside both repositories"),
        ('[messages]\noverrides = "../o/messages.json"', "must be outside both repositories"),
        ('[identity]\nmailmap = "missing"', "identity.mailmap: file not found"),
        ('[messages]\nfile = "x"', "unknown config key: messages.file"),
    ],
)
def test_invalid_messages_and_identity_sections(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(write(tmp_path, '[source]\nrepo = "../s"\n[output]\nrepo = "../o"\n' + body + "\n"))
