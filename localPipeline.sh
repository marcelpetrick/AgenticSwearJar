#!/usr/bin/env bash
set -euo pipefail
export GIT_PAGER=cat

coverage erase
coverage run -m unittest discover -v
coverage report
coverage json --quiet -o build/coverage/coverage.json
python3.14 - build/coverage/coverage.json <<'PY_GATE'
import json
import sys

# Line and branch coverage are separate gates; neither may drop below 100%.
totals = json.load(open(sys.argv[1], encoding="utf-8"))["totals"]
gates = {
    "line": (totals["covered_lines"], totals["num_statements"]),
    "branch": (totals["covered_branches"], totals["num_branches"]),
}
failed = False
for name, (covered, total) in gates.items():
    percent = 100.0 if total == 0 else 100.0 * covered / total
    print(f"{name} coverage: {covered}/{total} = {percent:.2f}% (gate 100%)")
    failed |= covered < total
sys.exit(1 if failed else 0)
PY_GATE
shellcheck ./*.sh
ruff check .
ruff format --check .
mypy
git --no-pager diff --no-ext-diff --check

printf '\nLocal pipeline passed.\n'
exit 0
