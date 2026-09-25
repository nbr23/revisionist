from pathlib import Path

import pytest

from revisionist.config import ConfigError, ensure_outside, load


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
