import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from builder import RepoBuilder
from hypothesis import HealthCheck, settings

from revisionist import config as config_module
from revisionist.config import Config

settings.register_profile(
    "dev",
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
settings.register_profile("thorough", parent=settings.get_profile("dev"), max_examples=200)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


@pytest.fixture(autouse=True, scope="session")
def isolated_git(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as mp:
        for name in [n for n in os.environ if n.startswith("GIT_")]:
            mp.delenv(name)
        mp.setenv("HOME", str(home))
        mp.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        mp.setenv("GIT_AUTHOR_NAME", "Fixture Author")
        mp.setenv("GIT_AUTHOR_EMAIL", "author@example.com")
        mp.setenv("GIT_COMMITTER_NAME", "Fixture Committer")
        mp.setenv("GIT_COMMITTER_EMAIL", "committer@example.com")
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
