import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from revisionist import config as config_module
from revisionist import engine, report, review, trufflehog
from revisionist import history as source_history
from revisionist.config import Config, ensure_outside
from revisionist.engine import RewriteResult
from revisionist.errors import RevisionistError
from revisionist.scrub import RuleSet, redact
from revisionist.verify import Violation, verify


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    rules = RuleSet()
    try:
        config = _load(args)
        rules = config.scrub.rules
        return args.handler(args, config)
    except RevisionistError as e:
        print(f"revisionist: {redact(str(e), rules)}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="revisionist")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    plan = commands.add_parser("plan", help="dry run: rewrite into a temporary directory")
    plan.add_argument("--config", type=Path, required=True)
    plan.add_argument("--report", type=Path, help="also write the full report as JSON")
    plan.set_defaults(handler=_plan)

    rewrite = commands.add_parser("rewrite", help="build the rewritten repository")
    rewrite.add_argument("--config", type=Path, required=True)
    rewrite.add_argument("--report", type=Path, help="also write the full report as JSON")
    rewrite.set_defaults(handler=_rewrite)

    edit = commands.add_parser("review", help="edit flagged commit messages in your editor")
    edit.add_argument("--config", type=Path, required=True)
    edit.add_argument("--all", action="store_true", help="also show commits already reviewed")
    edit.set_defaults(handler=_review)

    check = commands.add_parser("verify", help="check a rewritten repository")
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--repo", type=Path, help="repository to check (default: output.repo)")
    check.set_defaults(handler=_verify)

    return parser


def _load(args: argparse.Namespace) -> Config:
    config = config_module.load(args.config)
    if getattr(args, "report", None):
        ensure_outside(args.report, config.source.repo, config.output.repo)
    return config


def _plan(args: argparse.Namespace, config: Config) -> int:
    return _finish(engine.plan(config), args.report)


def _rewrite(args: argparse.Namespace, config: Config) -> int:
    try:
        result = engine.rewrite(config)
    except engine.VerificationFailed as e:
        result = e.result
    return _finish(result, args.report)


def _review(args: argparse.Namespace, config: Config) -> int:
    path = config.messages.overrides
    if path is None:
        raise RevisionistError("review needs messages.overrides in the config")
    result = engine.plan(config)
    rules = result.ingestion.rules if config.scrub.messages else None
    print(review.edit(path, result.history, result.flags, rules, args.all))
    return 0


def _finish(result: RewriteResult, report_path: Path | None) -> int:
    if report_path:
        report.write(result, report_path)
    print(report.summary(result))
    return 1 if result.violations else 0


def _verify(args: argparse.Namespace, config: Config) -> int:
    repo = (args.repo or config.output.repo).resolve()
    history = source_history.read(config.source.repo, config.source.branch)
    rules = trufflehog.ingest(config, history).rules
    violations = verify(repo, config, history, rules)
    if violations:
        _print_violations(violations, rules)
        return 1
    print("Verification passed")
    return 0


def _print_violations(violations: Sequence[Violation], rules: RuleSet) -> None:
    print(f"Verification failed with {len(violations)} violation(s):", file=sys.stderr)
    for violation in violations:
        print(f"  {redact(str(violation), rules)}", file=sys.stderr)
