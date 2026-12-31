# Container Deployment and Distributed Third-Party Notices

[Français](fr/DEPLOYMENT.md) · [Operations](OPERATIONS.md)

This guide documents two distribution-level contracts of Palier:

1. The container readiness probe in `Dockerfile` (`PALIER_BASE_PATH` and configured port).
2. The target-specific third-party notices and component inventory shipped inside native wheels.

## 1. Container Readiness Probe (`Dockerfile`)

The container image installs `/usr/local/bin/palier-entrypoint` and `/usr/local/bin/palier-healthcheck` (pure Python standard library; no `curl` or extra runtime dependency is required).

### Runtime configuration

- Default startup (empty `CMD`) executes:
  `palier run --host "${HOST:-0.0.0.0}" --port "${PORT:-8600}" "${APP:-app.py}"`
- Passing arguments overrides the default command and forwards directly to `palier "$@"`, for example:
  `docker run -e PALIER_BASE_PATH=/reports/ <image> run --host 0.0.0.0 --port 9000 app.py`
- `HOST`, `PORT`, and `APP` are container launcher variables (not `PALIER_*` runtime knobs).

### How `HEALTHCHECK` resolves the readiness endpoint

`palier-healthcheck` probes `http://<probe-host>:<port><prefix>/ready` directly without HTTP proxy interception:

- **Prefix**: reads `PALIER_BASE_PATH` and normalizes trailing slashes identically to `palier-server` (empty or `/` -> `/ready`; `/reports/` or `/reports` -> `/reports/ready`). Invalid prefixes exit with status `2`.
- **Port & host**: prefers `--port` / `--host` detected from PID 1 (`/proc/1/cmdline`), then the CLI defaults for an explicit run command; otherwise uses `PORT` / `HOST`, then defaults (`127.0.0.1:8600`). Wildcard bind addresses (`0.0.0.0`, `::`) are probed over loopback (`127.0.0.1`, `[::1]`).
- **Process readiness vs. application state**: `/ready` returns HTTP `200` when the server is not draining and at least one Python worker is ready (`503` otherwise). Application-level widget errors do not flip `/ready` to unhealthy.

Note: validating `palier-healthcheck` against a local prebuilt `palier-server` verifies the route and script behavior, not a full Docker daemon image build when no container engine is running.

## 2. Native Wheel Third-Party Notices and Inventory

Each native Palier wheel embeds the compiled `palier-server` binary and bundled Geist fonts (`OFL-1.1`). To keep redistributed binaries traceable to their locked sources without including build-only tools or foreign-platform crates:

- **License files** (`.dist-info/licenses/`):
  - `LICENSE` (Apache-2.0, Palier project)
  - `server/web/fonts/OFL.txt` (SIL Open Font License 1.1, Geist & Geist Mono)
  - `python/palier/notices/THIRD_PARTY_NOTICES.txt` (factual attribution, propagated Apache Arrow `NOTICE.txt` text, verbatim ISC/BSD/MIT notices)
- **Target-filtered machine inventory** (`palier/notices/third-party-inventory.json`):
  - Generated at wheel build time by `hatch_build.py` from `python/palier/notices/lock-inventory.json` after verifying `server/Cargo.lock` SHA-256.
  - Lists the Rust runtime dependencies resolved for the wheel’s target, not a symbol-level analysis of the optimized executable (`cargo tree --edges no-build,no-dev,no-proc-macro --target <triple>`), plus bundled font assets and the packaged binary's exact SHA-256.
  - Excludes build scripts, procedural macros, dev dependencies, and crates linked only on other operating systems.

### Refreshing and checking the inventory

```bash
python tools/native/third_party_notices.py --write
python tools/native/third_party_notices.py --check
python tools/native/third_party_notices.py --check-wheel dist/palier-*.whl
```

These files provide a factual technical provenance inventory tied to `server/Cargo.lock`; they do not constitute legal advice.
