#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

git --version
trufflehog --version
REVISIONIST_REQUIRE_TRUFFLEHOG=1 pytest -rs "$@"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
revisionist-fakerepo --preset golden --out "$work/source" --manifest "$work/manifest.json"
mkdir "$work/secrets"
cp tests/golden/rules.txt tests/golden/mailmap "$work/secrets/"
sed -e "s#@SOURCE@#$work/source#" -e "s#@OUTPUT@#$work/output#" -e "s#@SECRETS@#$work/secrets#" \
    tests/golden/revisionist.toml > "$work/secrets/revisionist.toml"
revisionist plan --config "$work/secrets/revisionist.toml"
