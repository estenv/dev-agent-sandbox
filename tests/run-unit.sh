#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$repo"

printf '==> Running tests/creation_options\n'
python3 -B -m unittest discover -v -s tests/creation_options

printf '\n==> Running tests/lifecycle\n'
python3 -B -m unittest discover -v -s tests/lifecycle -p 'test_*.py'

if [[ -d company/tests ]]; then
    printf '\n==> Running company/tests\n'
    python3 -B -m unittest discover -v -s company/tests -p 'test_*.py'
fi

printf '\nAll unit tests passed.\n'
