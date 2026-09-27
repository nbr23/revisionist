import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from revisionist.fakerepo import manifest as manifest_module

REPLACEMENT = b"the internal notes"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="scripted GIT_EDITOR for revisionist review")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    manifest = manifest_module.load(args.manifest)
    names = sorted({m.name for m in manifest.mentions}, key=len, reverse=True)
    if not names:
        return 0
    alternation = b"|".join(re.escape(name) for name in names)
    pattern = re.compile(rb"(?<![A-Za-z0-9_.-])(?:" + alternation + rb")(?![A-Za-z0-9_-])")
    lines = args.file.read_bytes().split(b"\n")
    edited = [line if line.startswith(b"@@@") else pattern.sub(REPLACEMENT, line) for line in lines]
    args.file.write_bytes(b"\n".join(edited))
    return 0


if __name__ == "__main__":
    sys.exit(main())
