import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

from revisionist import config as config_module
from revisionist.config import Config
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.fakerepo.env import isolated_git

settings.register_profile(
    "dev",
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
settings.register_profile("thorough", parent=settings.get_profile("dev"), max_examples=200)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


def pytest_sessionstart(session: pytest.Session) -> None:
    if os.environ.get("REVISIONIST_REQUIRE_TRUFFLEHOG") and shutil.which("trufflehog") is None:
        raise pytest.UsageError(
            "REVISIONIST_REQUIRE_TRUFFLEHOG is set but trufflehog is not on PATH"
        )


@pytest.fixture(autouse=True, scope="session")
def isolated_env() -> Iterator[None]:
    with isolated_git():
        yield


@pytest.fixture
def make_repo(tmp_path: Path) -> Callable[..., RepoBuilder]:
    def make(name: str = "source", **options: object) -> RepoBuilder:
        return RepoBuilder(tmp_path / name, **options)

    return make


@pytest.fixture
def source(make_repo: Callable[..., RepoBuilder]) -> RepoBuilder:
    return make_repo()


@pytest.fixture
def write_config(tmp_path: Path) -> Callable[..., Config]:
    def write(
        source: Path, output: Path | None = None, body: str = "", branch: str | None = "main"
    ) -> Config:
        output = output or tmp_path / "output"
        branch_line = f'branch = "{branch}"\n' if branch else ""
        text = f'[source]\nrepo = "{source}"\n{branch_line}\n[output]\nrepo = "{output}"\n\n{body}'
        path = tmp_path / "revisionist.toml"
        path.write_text(text)
        return config_module.load(path)

    return write
