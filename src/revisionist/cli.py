import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from revisionist import config as config_module
from revisionist import engine
from revisionist import history as source_history
from revisionist.errors import RevisionistError
from revisionist.verify import Violation, verify


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.handler(args)
    except engine.VerificationFailed as e:
        _print_violations(e.violations)
        return 1
    except RevisionistError as e:
        print(f"revisionist: {e}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="revisionist")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    rewrite = commands.add_parser("rewrite", help="build the rewritten repository")
    rewrite.add_argument("--config", type=Path, required=True)
    rewrite.set_defaults(handler=_rewrite)

    check = commands.add_parser("verify", help="check a rewritten repository")
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--repo", type=Path, help="repository to check (default: output.repo)")
    check.set_defaults(handler=_verify)

    return parser


def _rewrite(args: argparse.Namespace) -> int:
    config = config_module.load(args.config)
    result = engine.rewrite(config)
    kept = sum(1 for new in result.commit_map.values() if new)
    pruned = len(result.commit_map) - kept
    print(f"Rewrote {result.history.branch} into {result.output}")
    print(f"Commits: {len(result.commit_map)} in, {kept} out, {pruned} pruned")
    print("Verification passed")
    return 0


def _verify(args: argparse.Namespace) -> int:
    config = config_module.load(args.config)
    repo = (args.repo or config.output.repo).resolve()
    history = source_history.read(config.source.repo, config.source.branch)
    violations = verify(repo, config, history)
    if violations:
        _print_violations(violations)
        return 1
    print("Verification passed")
    return 0


def _print_violations(violations: Sequence[Violation]) -> None:
    print(f"Verification failed with {len(violations)} violation(s):", file=sys.stderr)
    for violation in violations:
        print(f"  {violation}", file=sys.stderr)
