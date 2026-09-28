import ast
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from revisionist.fakerepo import explore, oracle
from revisionist.fakerepo import manifest as manifest_module
from revisionist.fakerepo.builder import RepoBuilder
from revisionist.fakerepo.explore import DerivedConfig
from revisionist.fakerepo.generator import generate
from revisionist.fakerepo.manifest import Manifest, Reference, Settings

SETTINGS = Settings(commits=40, branches=2, tags=3)
ORACLE = Path(oracle.__file__)
ALLOWED = {
    "revisionist.gitio",
    "revisionist.policy",
    "revisionist.fakerepo.manifest",
}


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Manifest]:
    root = tmp_path_factory.mktemp("generated")
    manifest = generate(11, SETTINGS, root / "source")
    manifest_module.dump(manifest, root / "manifest.json")
    return root / "source", root / "manifest.json", manifest


def rewrite(
    tmp_path: Path,
    generated: tuple[Path, Path, Manifest],
    derived: DerivedConfig,
    *,
    name: str = "out",
    source: Path | None = None,
    review: bool = False,
) -> Path:
    default_source, manifest_path, _ = generated
    secrets = tmp_path / f"{name}-secrets"
    if (tmp_path / "overrides.json").exists():
        secrets.mkdir()
        shutil.copy(tmp_path / "overrides.json", secrets / "messages.json")
    config = explore.write(
        derived, source=source or default_source, output=tmp_path / name, secrets=secrets
    )
    if review:
        proc = explore.revisionist("review", "--config", config, manifest=manifest_path)
        assert proc.returncode == 0, proc.stderr.decode()
        shutil.copy(secrets / "messages.json", tmp_path / "overrides.json")
    for command in ("rewrite", "verify"):
        proc = explore.revisionist(command, "--config", config)
        assert proc.returncode == 0, (command, proc.stdout.decode(), proc.stderr.decode())
    return tmp_path / name


def leaks(problems: list[oracle.Problem], manifest: Manifest) -> bool:
    text = "\n".join(map(str, problems)).encode()
    return any(value in text for secret in manifest.secrets for value in secret.values)


def test_derived_config_satisfies_the_oracle(
    tmp_path: Path, generated: tuple[Path, Path, Manifest]
) -> None:
    _, _, manifest = generated
    derived = explore.derive(manifest)
    output = rewrite(tmp_path, generated, derived, review=True)
    assert oracle.check(output, manifest, reviewed=True) == []

    again = rewrite(tmp_path, generated, derived, name="again")
    assert oracle.same_refs(output, again)
    twice = rewrite(tmp_path, generated, derived, name="twice", source=output)
    assert oracle.same_refs(output, twice)


def test_mentions_need_review(tmp_path: Path, generated: tuple[Path, Path, Manifest]) -> None:
    _, _, manifest = generated
    output = rewrite(tmp_path, generated, explore.derive(manifest))
    assert oracle.check(output, manifest, reviewed=False) == []
    problems = oracle.check(output, manifest, reviewed=True)
    assert {p.check for p in problems} == {"mention"}
    assert len(problems) == len(manifest.mentions)


def without_rule(derived: DerivedConfig, prefix: str) -> DerivedConfig:
    return replace(derived, rules=tuple(r for r in derived.rules if not r.id.startswith(prefix)))


MUTATIONS = {
    "exclude": (
        lambda d: replace(d, exclude=tuple(p for p in d.exclude if p != "TODO.md")),
        {"dropped", "tip"},
    ),
    "follow-content": (lambda d: replace(d, follow_content=False), {"dropped", "tip"}),
    "literal-rule": (lambda d: without_rule(d, "codename"), {"secret"}),
    "regex-rule": (lambda d: without_rule(d, "ticket"), {"secret"}),
    "credentials": (
        lambda d: without_rule(without_rule(replace(d, trufflehog=False), "github"), "aws"),
        {"secret"},
    ),
    "mailmap": (lambda d: replace(d, mailmap=d.mailmap[1:]), {"identity"}),
    "time": (lambda d: replace(d, time=None), {"time"}),
}


@pytest.mark.parametrize("mutation", sorted(MUTATIONS))
def test_oracle_catches_what_verify_cannot(
    tmp_path: Path, generated: tuple[Path, Path, Manifest], mutation: str
) -> None:
    _, _, manifest = generated
    mutate, expected = MUTATIONS[mutation]
    output = rewrite(tmp_path, generated, mutate(explore.derive(manifest)))
    problems = oracle.check(output, manifest, reviewed=False)
    assert {p.check for p in problems} == expected, problems
    assert not leaks(problems, manifest)


def test_oracle_checks_the_source_itself(generated: tuple[Path, Path, Manifest]) -> None:
    source, _, manifest = generated
    problems = oracle.check(source, manifest, reviewed=True)
    assert {p.check for p in problems} >= {
        "refs",
        "secret",
        "dropped",
        "identity",
        "time",
        "mention",
        "tip",
    }
    assert not leaks(problems, manifest)


def test_oracle_checks_references(
    source: RepoBuilder, generated: tuple[Path, Path, Manifest]
) -> None:
    _, _, manifest = generated
    target = source.commit({"a.txt": "a\n"}, message="Add a (#1)\n")
    stale = "0123456789"
    source.commit({"b.txt": "b\n"}, message=f"Fix b (#2)\n\nReverts {target[:7]} and {stale}.\n")
    references = (
        Reference("commit", "", 2, "", 1, b"abcdef0", True),
        Reference("commit", "", 2, "", 1, stale.encode(), True),
        Reference("commit", "", 2, "", 3, b"fedcba9", False),
        Reference("commit", "", 2, "", 3, stale.encode(), False),
        Reference("commit", "", 2, "", 3, stale.encode(), True),
    )
    problems = oracle.check(source.path, replace(manifest, references=references), reviewed=False)
    assert [str(p) for p in problems if p.check == "reference"] == [
        f"[reference] reference 1 in commit #2 does not name commit #1 as {target[:10]}",
        "[reference] reference 2 in commit #2 changed, but its target is gone",
        "[reference] reference 4: commit #3 is missing",
    ]


def test_oracle_is_independent_of_the_engine() -> None:
    tree = ast.parse(ORACLE.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            if node.module == "revisionist":
                imported |= {f"revisionist.{alias.name}" for alias in node.names}
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    project = {name for name in imported if name.startswith("revisionist")}
    assert project - {"revisionist"} <= ALLOWED
    assert not any(name.startswith("git_filter_repo") for name in imported)
