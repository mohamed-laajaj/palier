# Contributing to Palier

Palier keeps a small, strict surface: one Rust server, one Python reactive core, and zero frontend build tooling. Changes should keep that boundary intact.

## Local setup

Requirements: Python 3.11+, Rust (stable), Node 22+, and `uv`.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,postgres,bigquery,plotly]" ruff mypy
cargo build --release --locked --manifest-path server/Cargo.toml
```

## Checks before opening a pull request

```sh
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
- **Documentation**: keep `docs/` and `docs/fr/` in sync for any setting, CLI option, or public API change.
- **Security**: report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
