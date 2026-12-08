import argparse
import dataclasses
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import get_type_hints

from revisionist.config import ensure_outside
from revisionist.errors import RevisionistError
from revisionist.fakerepo import explore as explore_module
from revisionist.fakerepo import manifest as manifest_module
from revisionist.fakerepo import oracle
from revisionist.fakerepo.generator import PRESETS, FakeRepoError, generate
from revisionist.fakerepo.manifest import Manifest, Settings


def fakerepo(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="revisionist-fakerepo", description="generate a messy git repository and its manifest"
    )
    parser.add_argument("--seed", type=int, help="random seed (default: the preset's)")
    parser.add_argument("--preset", choices=sorted(PRESETS), help="named seed and settings")
    parser.add_argument("--out", type=Path, required=True, help="repository to create")
    parser.add_argument("--manifest", type=Path, required=True, help="manifest JSON to write")
    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    args = parser.parse_args(argv)
    try:
        seed, settings = PRESETS[args.preset] if args.preset else (None, Settings())
        seed = args.seed if args.seed is not None else seed
        if seed is None:
            raise FakeRepoError("--seed is required without --preset")
        settings = apply_settings(settings, args.overrides)
        ensure_outside(args.manifest, args.out)
        manifest = generate(seed, settings, args.out)
        manifest_module.dump(manifest, args.manifest)
    except RevisionistError as e:
        print(f"revisionist-fakerepo: {e}", file=sys.stderr)
        return 2
    print(summary(manifest, args.out, args.manifest))
    return 0


def explore(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="revisionist-explore",
        description="generate a repository, run revisionist on it, check the result",
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    single = commands.add_parser("run", help="explore one seed")
    single.add_argument("--seed", type=int, required=True)
    single.add_argument("--keep", action="store_true", help="keep the work dir on success")
    single.set_defaults(handler=_run)

    batch = commands.add_parser("batch", help="explore a range of seeds")
    batch.add_argument("--seeds", required=True, metavar="FIRST..LAST")
    batch.add_argument("--vary", action="store_true", help="draw settings from each seed")
    batch.set_defaults(handler=_batch)

    for sub in (single, batch):
        sub.add_argument("--set", dest="overrides", action="append", default=[], metavar="K=V")
        sub.add_argument(
            "--config", type=Path, help="config template (@SOURCE@, @OUTPUT@, @SECRETS@, @HERE@)"
        )
        sub.add_argument("--workdir", type=Path, help="parent directory for work dirs")

    check = commands.add_parser("check", help="check an output repository against a manifest")
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--repo", type=Path, required=True)
    check.add_argument("--unreviewed", action="store_true", help="skip the mention check")
    check.set_defaults(handler=_check)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except RevisionistError as e:
        print(f"revisionist-explore: {e}", file=sys.stderr)
        return 2


def _explore_one(args: argparse.Namespace, seed: int, settings: Settings) -> bool:
    workdir = Path(tempfile.mkdtemp(prefix=f"revisionist-explore-{seed}-", dir=args.workdir))
    outcome = explore_module.run(seed, settings, workdir, args.config)
    print(outcome.report(), flush=True)
    if outcome.ok and not getattr(args, "keep", False):
        shutil.rmtree(workdir)
    return outcome.ok


def _run(args: argparse.Namespace) -> int:
    settings = apply_settings(Settings(), args.overrides)
    return 0 if _explore_one(args, args.seed, settings) else 1


def _batch(args: argparse.Namespace) -> int:
    first, sep, last = args.seeds.partition("..")
    if not (sep and first.isdigit() and last.isdigit() and int(first) <= int(last)):
        raise FakeRepoError(f"--seeds expects FIRST..LAST, got {args.seeds!r}")
    failed = []
    for seed in range(int(first), int(last) + 1):
        base = explore_module.random_settings(seed) if args.vary else Settings()
        settings = apply_settings(base, args.overrides)
        if not _explore_one(args, seed, settings):
            failed.append(explore_module.replay(seed, settings, args.config))
    print(f"{int(last) - int(first) + 1 - len(failed)} passed, {len(failed)} failed")
    for command in failed:
        print(f"  {command}")
    return 1 if failed else 0


def _check(args: argparse.Namespace) -> int:
    manifest = manifest_module.load(args.manifest)
    problems = oracle.check(args.repo, manifest, reviewed=not args.unreviewed)
    for problem in problems:
        print(problem)
    print(f"{len(problems)} problem(s)")
    return 1 if problems else 0


def apply_settings(settings: Settings, overrides: Sequence[str]) -> Settings:
    hints = get_type_hints(Settings)
    changes = {}
    for override in overrides:
        key, sep, raw = override.partition("=")
        if not sep or key not in hints:
            raise FakeRepoError(f"unknown setting {override!r}")
        changes[key] = _parse(key, hints[key], raw)
    return dataclasses.replace(settings, **changes)


def _parse(key: str, kind: object, raw: str) -> object:
    try:
        if kind is bool:
            if raw not in ("true", "false"):
                raise ValueError(raw)
            return raw == "true"
        if kind is int:
            return int(raw)
        if kind is float:
            return float(raw)
        if kind is str:
            return raw
        start, sep, end = raw.partition("-")
        if not sep:
            raise ValueError(raw)
        return (start, end)
    except ValueError:
        raise FakeRepoError(f"invalid value for {key}: {raw!r}") from None


def summary(manifest: Manifest, out: Path, path: Path) -> str:
    structure = manifest.structure
    locations = sum(len(secret.locations) for secret in manifest.secrets)
    return "\n".join(
        [
            f"Generated {out} (seed {manifest.seed}), {manifest.branch} at {manifest.source_tip}",
            f"  merges: {len(structure.merges)} ({len(structure.octopus)} octopus)",
            f"  tags: {len(structure.tags)}",
            f"  secrets: {len(manifest.secrets)} at {locations} locations",
            f"  dropped paths: {len(manifest.dropped)}",
            f"  retired identities: {len(manifest.identities)}",
            f"  time violations: {len(manifest.violations)}",
            f"  mentions: {len(manifest.mentions)}",
            f"  references: {len(manifest.references)}",
            f"Manifest written to {path}",
        ]
    )
