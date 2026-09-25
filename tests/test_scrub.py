from pathlib import Path

import pytest

from revisionist.config import ConfigError, load
from revisionist.scrub import (
    RuleError,
    RuleSet,
    is_binary,
    literal_rule,
    parse_rule_file,
    regex_rule,
)

R = b"[gone]"


def test_literal_replacement_and_counts() -> None:
    rules = RuleSet((literal_rule("a", b"s3cr3t", R),))
    assert rules.scrub(b"x s3cr3t y s3cr3t") == (b"x [gone] y [gone]", {"a": 2})
    assert rules.scrub(b"clean") == (b"clean", {})


def test_longer_literals_apply_first() -> None:
    rules = RuleSet(
        (literal_rule("short", b"abc", b"<s>"), literal_rule("long", b"abcdef", b"<l>"))
    )
    assert rules.scrub(b"abcdef abc") == (b"<l> <s>", {"long": 1, "short": 1})


def test_regexes_apply_after_literals_in_declaration_order() -> None:
    rules = RuleSet(
        (
            regex_rule("r1", rb"token=\w+", b"token=<r1>"),
            literal_rule("lit", b"token=abc", b"<lit>"),
            regex_rule("r2", rb"<r1>", b"<r2>"),
        )
    )
    assert rules.scrub(b"token=abc token=xyz") == (
        b"<lit> token=<r2>",
        {"lit": 1, "r1": 1, "r2": 1},
    )


def test_regex_group_references_and_flags() -> None:
    rules = RuleSet((regex_rule("pw", rb"(?i)(password\s*=\s*)\S+", rb"\1<hidden>"),))
    assert rules.scrub(b"PASSWORD = hunter2\n") == (b"PASSWORD = <hidden>\n", {"pw": 1})


def test_only_changing_matches_count() -> None:
    rules = RuleSet(
        (
            regex_rule("pw", rb"password=\S+", b"password=<hidden>"),
            literal_rule("same", b"keep", b"keep"),
        )
    )
    assert rules.scrub(b"password=<hidden> keep") == (b"password=<hidden> keep", {})
    assert rules.scrub(b"password=x password=<hidden>") == (
        b"password=<hidden> password=<hidden>",
        {"pw": 1},
    )


def test_multiline_regex() -> None:
    rules = RuleSet((regex_rule("key", rb"(?s)-----BEGIN KEY-----.*?-----END KEY-----", R),))
    data = b"a\n-----BEGIN KEY-----\nline1\nline2\n-----END KEY-----\nb\n"
    assert rules.scrub(data) == (b"a\n[gone]\nb\n", {"key": 1})


def test_matching_reports_rule_ids() -> None:
    rules = RuleSet((literal_rule("a", b"s3cr3t", R), regex_rule("b", rb"\d{4}", R)))
    assert rules.matching(b"\0s3cr3t 1234") == ("a", "b")
    assert rules.matching(b"nothing") == ()


def test_invalid_rules() -> None:
    with pytest.raises(RuleError, match="literal is empty"):
        literal_rule("x", b"", R)
    with pytest.raises(RuleError, match="empty string"):
        regex_rule("x", rb"a*", R)
    with pytest.raises(RuleError, match="invalid regex") as raised:
        regex_rule("x", rb"(unclosed-s3cr3t", R)
    assert "s3cr3t" not in str(raised.value)


def test_rule_repr_hides_patterns() -> None:
    rule = regex_rule("pw", rb"hunter2", b"hidden-replacement")
    assert "hunter2" not in repr(rule)
    assert "hidden-replacement" not in repr(rule)
    assert "hunter2" not in repr(RuleSet((rule,)))


def test_is_binary() -> None:
    assert is_binary(b"abc\0def")
    assert not is_binary(b"plain text\n")
    assert not is_binary(b"x" * 8192 + b"\0")


def test_rule_file_syntax(tmp_path: Path) -> None:
    path = tmp_path / "rules.txt"
    path.write_bytes(
        b"bare-literal\r\n"
        b"literal:prefixed==>custom\n"
        b"\n"
        b"regex:key-\\d+\n"
        b"arrows==>in==>replacement\n"
        b"latin\xe9\n"
    )
    rules = parse_rule_file(path, R)
    assert [(r.id, r.pattern, r.replacement, r.is_regex) for r in rules] == [
        ("rules.txt:1", b"bare-literal", R, False),
        ("rules.txt:2", b"prefixed", b"custom", False),
        ("rules.txt:4", rb"key-\d+", R, True),
        ("rules.txt:5", b"arrows==>in", b"replacement", False),
        ("rules.txt:6", b"latin\xe9", R, False),
    ]


def test_rule_file_rejects_globs_and_missing_files(tmp_path: Path) -> None:
    path = tmp_path / "rules.txt"
    path.write_bytes(b"glob:*.key\n")
    with pytest.raises(RuleError, match=r"rules.txt:1: glob: rules are not supported"):
        parse_rule_file(path, R)
    with pytest.raises(RuleError, match="not found"):
        parse_rule_file(tmp_path / "missing.txt", R)


def config_file(tmp_path: Path, scrub: str) -> Path:
    path = tmp_path / "revisionist.toml"
    path.write_text(f'[source]\nrepo = "s"\n[output]\nrepo = "o"\n{scrub}')
    return path


def test_scrub_config(tmp_path: Path) -> None:
    (tmp_path / "rules.txt").write_bytes(b"from-file\n")
    path = config_file(
        tmp_path,
        '[scrub]\nreplacement = "<x>"\nrule_files = ["rules.txt"]\nmessages = false\n'
        'binary = "skip"\n'
        '[[scrub.rules]]\nid = "host"\nliteral = "build.corp.example"\nreplacement = "example"\n'
        "[[scrub.rules]]\nid = \"pw\"\nregex = 'pw=\\S+'\n",
    )
    scrub = load(path).scrub
    assert (scrub.messages, scrub.binary) == (False, "skip")
    assert [(r.id, r.pattern, r.replacement) for r in scrub.rules.rules] == [
        ("host", b"build.corp.example", b"example"),
        ("pw", rb"pw=\S+", b"<x>"),
        ("rules.txt:1", b"from-file", b"<x>"),
    ]


def test_scrub_defaults(tmp_path: Path) -> None:
    scrub = load(config_file(tmp_path, "")).scrub
    assert (bool(scrub.rules), scrub.messages, scrub.binary) == (False, True, "fail")
    path = config_file(tmp_path, '[[scrub.rules]]\nid = "a"\nliteral = "x"\n')
    assert load(path).scrub.rules.rules[0].replacement == b"***REMOVED***"


@pytest.mark.parametrize(
    ("scrub", "message"),
    [
        ('[scrub]\nbinary = "maybe"\n', "scrub.binary must be one of fail, skip"),
        ('[scrub]\ncolour = "x"\n', "unknown config key: scrub.colour"),
        ('[[scrub.rules]]\nliteral = "x"\n', r"missing scrub.rules\[0\].id"),
        ('[[scrub.rules]]\nid = "a"\n', "exactly one of literal or regex"),
        ('[[scrub.rules]]\nid = "a"\nliteral = "x"\nregex = "y"\n', "exactly one"),
        ('[[scrub.rules]]\nid = "a"\nliteral = "x"\nextra = 1\n', r"scrub.rules\[0\].extra"),
        ('[[scrub.rules]]\nid = "a"\nregex = "("\n', "rule a: invalid regex"),
        (
            '[[scrub.rules]]\nid = "a"\nliteral = "x"\n[[scrub.rules]]\nid = "a"\nliteral = "y"\n',
            "duplicate scrub rule id: a",
        ),
        ('[scrub]\nrule_files = ["missing.txt"]\n', "rule file not found"),
        ("[scrub]\nrules = [1]\n", r"scrub.rules\[0\] must be a table"),
    ],
)
def test_invalid_scrub_config(tmp_path: Path, scrub: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(config_file(tmp_path, scrub))
