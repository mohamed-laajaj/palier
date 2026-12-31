#!/usr/bin/env bash
# Exercise the same public Python entry point as an installed application.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---full}" in
    --full) full=true ;;
    --landing) full=false ;;
    --help|-h) echo 'Usage: scripts/devloop.sh [--full | --landing]'; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
esac
if [[ -x .venv/bin/python ]]; then
    python_bin=.venv/bin/python
else
    python_bin=python3
fi
export PYTHONPATH="$PWD/python${PYTHONPATH:+:$PYTHONPATH}"
"$python_bin" tools/check_debug_only.py --check
"$python_bin" tools/check_debug_only.py --cases
for file in server/web/*.js assets/studio/*.js; do node --check "$file"; done
node tests/test_native_views.mjs
"$python_bin" -m doctest docs/REACTIVITY.txt docs/fr/REACTIVITY.txt
if "$full"; then
    cargo test --locked --manifest-path server/Cargo.toml
    cargo build --locked --release --manifest-path server/Cargo.toml
    "$python_bin" -m pytest -q
else
    echo "Quick checks only: no release binary, HTTP integration or packaging tests."
    "$python_bin" -m pytest -q tests/test_reactive*.py tests/test_row_ids.py
fi
