import argparse
import dataclasses
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import get_type_hints

from revisionist.config import ensure_outside
from revisionist.errors import RevisionistError
from revisionist.fakerepo import manifest as manifest_module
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
            f"Manifest written to {path}",
        ]
    )
