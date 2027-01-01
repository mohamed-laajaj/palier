# Contributing to Palier

Palier keeps a small, strict surface: one Rust server, one Python reactive core, and zero frontend build tooling. Changes should keep that boundary intact.

## Feature decisions

Before adding a public capability or new API, answer these four questions briefly in the issue, proposal, or pull request:

1. **User problem**: what concrete task hurts or fails today, and what is the current workaround?
2. **Work removed**: what code, steps, errors, or friction disappear before vs. after?
3. **New concepts**: can the existing API, a better default, or a recipe solve it without a new public symbol?
4. **Real-app proof**: which runnable workflow, independent result check, and edge case prove the benefit? Mark untested claims as hypotheses.

If the need is unproven, start with an example or experiment rather than a public API. For a bug fix, provide a reproduction and a regression test instead. For documentation or maintenance, state the intent and how you verified it. Keep each pull request focused on one outcome.

## AI-assisted contributions

AI tools may assist with research, code, and tests. The contributor remains responsible for understanding and verifying the diff. Mention material AI assistance and the checks actually run in the pull request. A second model's agreement is not a test. Keep private inputs, transcripts, and local paths out of public submissions.

## Release boundaries

Merging a pull request does not trigger a release. Keep user-visible notes under `Unreleased` in `CHANGELOG.md` and `docs/fr/CHANGELOG.md` until a release is selected. Do not bump versions (`pyproject.toml`, `server/Cargo.toml`, `python/palier/_version.py`) in feature, fix, or documentation PRs; reserve version bumps for a dedicated `release/<version>` PR checked by `tools/check_version_bump.py`. Creating a version tag is a separate publishing action.

## Local setup

Requirements: Python 3.11+, Rust (stable), Node 22+, and `uv`.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,postgres,bigquery,plotly]" ruff mypy
cargo build --release --locked --manifest-path server/Cargo.toml
```

## Checks before opening a pull request

For a quick local pass after setup, run `bash scripts/devloop.sh --landing` (`--full` adds the release binary and Python suite). Before opening a PR, run the checks matching your change:

```sh
python tools/check_version_bump.py --base origin/main
ruff check python tests tools
mypy python/palier
cargo fmt --manifest-path server/Cargo.toml --check
cargo clippy --locked --manifest-path server/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path server/Cargo.toml
python tools/native/third_party_notices.py --check
python tools/check_debug_only.py --cases && python tools/check_debug_only.py --check
python tools/native/check_profiles.py --check-contract
for f in server/web/*.js assets/studio/*.js; do node --check "$f"; done
node tests/test_native_views.mjs
python -m doctest docs/REACTIVITY.txt docs/fr/REACTIVITY.txt
python -m pytest -q
```

## Guidelines

- **Dependencies**: keep runtime dependencies minimal. Do not add upper version caps in `pyproject.toml`. If you change `server/Cargo.lock`, run `python tools/native/third_party_notices.py --write`.
- **Compatibility**: follow [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md). Do not break stable `p.*` signatures in `1.x`.
- **Documentation (two-tier EN/FR)**: keep Tier 1 entry & contract docs (`README.md`, `docs/README.md`, `docs/EXAMPLES.md`, `docs/COMPATIBILITY.md`, `CHANGELOG.md` and their `docs/fr/` counterparts) in sync in the same PR. For Tier 2 reference guides (`OPERATIONS`, `SIZING`, `REMOTE_TABLES`, `CHAT_ARCHITECTURE`, etc.), update English immediately and batch-sync French before a release PR (noting the synchronized version at the top when needed).
- **Security**: report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
