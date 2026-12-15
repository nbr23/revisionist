import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from revisionist.fakerepo import explore
from revisionist.fakerepo.cli import apply_settings
from revisionist.fakerepo.generator import generate, validate
from revisionist.fakerepo.manifest import Settings

EXPLORE = Path(sys.executable).with_name("revisionist-explore")
EXAMPLES = 40 if os.environ.get("HYPOTHESIS_PROFILE") == "thorough" else 3
SMALL = Settings(commits=30, branches=1, tags=2)
REGRESSIONS: list[tuple[int, dict[str, object]]] = [
    (
        4012,
        {
            "zone": "Pacific/Apia",
            "start": "2011-12-15",
            "days": 40,
            "commits": 80,
            "mode": "inside",
            "active_hours": ("00:00", "24:00"),
        },
    ),
]


def replayed_settings(command: str) -> Settings:
    words = shlex.split(command)
    pairs = [words[i + 1] for i, word in enumerate(words) if word == "--set"]
    return apply_settings(Settings(), pairs)


@pytest.mark.parametrize("seed", range(20))
def test_random_settings_are_valid_and_replayable(seed: int) -> None:
    drawn = explore.random_settings(seed)
    validate(drawn)
    assert explore.random_settings(seed) == drawn
    assert replayed_settings(explore.replay(seed, drawn)) == drawn


def test_exclude_spellings_never_cover_kept_paths(tmp_path: Path) -> None:
    manifest = generate(5, SMALL, tmp_path / "source")
    kept = manifest.expect.tip_paths
    for pattern in explore.derive(manifest).exclude:
        for spelling in explore._spellings(pattern, manifest):
            if spelling.startswith("**/"):
                name = spelling.removeprefix("**/").encode()
                assert not any(path.rsplit(b"/", 1)[-1] == name for path in kept), spelling
            elif spelling != pattern:
                assert not any(path.startswith(spelling.encode() + b"/") for path in kept)
    spellings = set(explore._spellings("notes/.gitkeep", manifest))
    assert "notes" in spellings and "**/.gitkeep" not in spellings


def test_a_broken_config_fails_with_a_replay_command(tmp_path: Path) -> None:
    manifest = generate(5, SMALL, tmp_path / "preview")
    broken = replace(explore.derive(manifest), mailmap=manifest.identities[1:])
    template = tmp_path / "template" / "revisionist.toml"
    template.parent.mkdir()
    template.write_text(explore.render(broken, template.parent))

    outcome = explore.run(5, SMALL, tmp_path / "work", template)
    assert not outcome.ok
    assert {p.check for p in outcome.problems} == {"identity"}
    report = outcome.report()
    assert "revisionist-explore run --seed 5" in report and f"--config {template}" in report
    assert replayed_settings(outcome.replay) == SMALL


def test_cli(tmp_path: Path) -> None:
    source = tmp_path / "source"
    generate(5, SMALL, source)
    subprocess.run(
        [
            Path(sys.executable).with_name("revisionist-fakerepo"),
            "--seed",
            "5",
            "--out",
            tmp_path / "copy",
        ]
        + ["--manifest", tmp_path / "manifest.json"]
        + [f"--set={k}" for k in ("commits=30", "branches=1", "tags=2")],
        check=True,
        capture_output=True,
    )
    check = subprocess.run(
        [EXPLORE, "check", "--manifest", tmp_path / "manifest.json", "--repo", source],
        capture_output=True,
        check=False,
    )
    assert check.returncode == 1
    assert b"[secret]" in check.stdout and b"problem(s)" in check.stdout
    bad = subprocess.run([EXPLORE, "batch", "--seeds", "5..2"], capture_output=True, check=False)
    assert bad.returncode == 2 and b"FIRST..LAST" in bad.stderr


@settings(max_examples=EXAMPLES)
@example(seed=766)
@given(seed=st.integers(0, 2**32 - 1))
def test_random_scenarios(tmp_path_factory: pytest.TempPathFactory, seed: int) -> None:
    outcome = explore.run(seed, explore.random_settings(seed), tmp_path_factory.mktemp("explore"))
    assert outcome.ok, outcome.report()


@pytest.mark.parametrize(("seed", "overrides"), REGRESSIONS)
def test_regressions(tmp_path: Path, seed: int, overrides: dict[str, object]) -> None:
    outcome = explore.run(seed, replace(Settings(), **overrides), tmp_path / "work")
    assert outcome.ok, outcome.report()
