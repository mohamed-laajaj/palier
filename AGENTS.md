# Working on Palier

Help Python developers turn data into trustworthy apps without a frontend build step.

## Non-negotiable invariants

1. **No frontend build chain**: one Rust server, one Python reactive core, native JS/CSS only.
2. **Minimal base install**: `pip install palier` depends on `pyarrow` only — no `numpy`, no `polars`, no upper version caps in `pyproject.toml`.
3. **One reactive model**: `state` / `derived` / `view` / `query` / `stream` / `command`. Do not introduce a second reactivity grammar.
4. **Strict `1.x` compatibility**: follow [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md). `palier.__all__` already exports 87 public names — try the existing API, a better default, or a recipe before adding a public symbol.
5. **Correctness over convenience**: verify actual data rows, exported files, or durable receipts, never just a success status.

## Before editing

- Read [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md).
- Check the current branch, base commit, and local edits. Distinguish the published PyPI package from the working tree. Never discard unrelated work.
- Respect the requested mode (`ANALYSE`, `CONCEPTION`, `IMPLÉMENTATION`, `QUALIFICATION`): do not modify files during analysis or design.
- For a feature, answer the four questions in [CONTRIBUTING.md](CONTRIBUTING.md) before writing code. For a bug fix, reproduce the failure first.
- Use synthetic data only. Keep private reports, local paths, and credentials out of public files. Follow [SECURITY.md](SECURITY.md) for security reports.

## Change and verify

- Keep each branch and PR focused on one outcome; keep unrelated refactors out. Avoid growing monolithic modules (`server/src/http.rs`, `tables.rs`, `app.rs`, `python/palier/export.py`) when a responsibility can be cleanly isolated.
- Add a focused regression test next to related tests. Follow the two-tier EN/FR doc rule in [CONTRIBUTING.md](CONTRIBUTING.md), and keep `llms.txt` aligned with `palier docs --llm`.
- Start with the narrowest relevant test. For a quick local pass after setup, run `bash scripts/devloop.sh --landing` (see [CONTRIBUTING.md](CONTRIBUTING.md) for full checks).
- Do not spawn parallel review agents by default; reserve independent contradiction or qualification for engine, public API, data/SQL, multi-session, or release changes.

## Handoff and releases

- Report what changed, the exact commands run and results, what was not tested, and any remaining risk. Never report human trials or checks that did not occur.
- **Never bump versions in feature, fix, or docs PRs.** Version files (`pyproject.toml`, `server/Cargo.toml`, `python/palier/_version.py`) change only in dedicated `release/<version>` PRs checked by `tools/check_version_bump.py`.
- Merge, tag, and PyPI publication require explicit maintainer authorization; a version tag triggers the release workflow.
