import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager

IDENTITY = {
    "GIT_AUTHOR_NAME": "Fixture Author",
    "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Fixture Committer",
    "GIT_COMMITTER_EMAIL": "committer@example.com",
}


@contextmanager
def isolated_git() -> Iterator[None]:
    saved = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="revisionist-home-") as home:
        for name in [n for n in os.environ if n.startswith("GIT_")]:
            del os.environ[name]
        os.environ.update(
            HOME=home, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", **IDENTITY
        )
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)
