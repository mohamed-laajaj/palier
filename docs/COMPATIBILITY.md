# Compatibility, releases and support

[Français](fr/COMPATIBILITY.md) · [Migration](MIGRATION.md) · [Operations](OPERATIONS.md) · [Trust boundaries](THREAT_MODEL.md)

This page states the compatibility, platform and support commitments for the Palier 1.x line. Nothing here is a warranty or a service level. The [Apache 2.0 license](../LICENSE) applies, including its disclaimer of warranty and liability.

## Python, platforms and dependencies

### Python and dependencies

Palier requires Python 3.11 or newer. The declared minimum versions are:

| Install | Minimum |
|---|---|
| `palier` | `pyarrow>=26.0.1` |
| `palier[data]` | `polars>=1` |
| `palier[duckdb]`, `palier[remote]` | `polars>=1`, `duckdb>=1.5` |
| `palier[postgres]` | `polars>=1`, `asyncpg>=0.29` |
| `palier[bigquery]` | `polars>=1`, `google-cloud-bigquery>=3.35` |
| `palier[bigquery-storage]` | `polars>=1`, `google-cloud-bigquery[bqstorage]>=3.47` |
| `palier[plotly]` | `plotly>=5` |

CI also checks [floor and current profiles](DEPENDENCIES.md) on Linux.

### Type checking

The package ships inline type hints (`py.typed`). A local dataset's `distinct(column)` returns a list for static data and inside a derived calculation, but a `Derived` for reactive data outside that calculation. SQL warehouses return a `Derived`. Pass either result directly to `p.select`. For a one-time read outside a calculation, narrow the type first: `values = result.peek() if isinstance(result, p.Derived) else result`. Wait for the result before using `peek()`: an SQL query may still be pending. Pass the derived value to a widget instead of taking a snapshot at mount.

An untyped input such as a PyArrow table inferred as `Any` or `Unknown` can make overload resolution for `p.data` miss a downstream keyword typo. For an untyped in-memory input, pass it through a function parameter annotated as `object` before calling `p.data`.

### Platforms

- Binary wheels: macOS on Apple silicon, Windows x86-64, Linux x86-64 and Linux ARM64 (`manylinux_2_28`, glibc 2.28 or newer).
- Elsewhere: build from source with Rust. No wheel is published for musl or Intel Macs.
- The continuous integration workflow runs on Python 3.11 (plus 3.13 compatibility) on Ubuntu, macOS and Windows, with browser runs in Chromium and WebKit on Linux, plus lint (`ruff`, `mypy`, `clippy`, `rustfmt`) and Linux ARM64 wheel builds. Firefox is not part of those runs.
- BigQuery support is tested with a simulated SDK, not against Google Cloud. See [remote tables](REMOTE_TABLES.md#bigquery).

### Migration, contributions and publication

- [Migrating Palier](MIGRATION.md) covers upgrades across 1.x releases, including [1.2 to 1.3](MIGRATION.md#from-palier-12-to-13), as well as development builds and earlier prototypes. Palier is not a drop-in Streamlit runtime.
- To contribute, follow [CONTRIBUTING.md](../CONTRIBUTING.md).
- Section 5 of the license applies to contributions: unless you state otherwise, what you submit for inclusion is under the same license.
- Private vulnerability reporting is enabled on the repository; see [SECURITY.md](../SECURITY.md).
- The release workflow builds and verifies the 5 publishable distributions (Linux x86-64, Linux ARM64, macOS ARM64, Windows x86-64, sdist) for a `v*` tag matching `pyproject.toml`, requiring same-SHA qualification and seal verification before trusted publishing.

## 1.x stability policy

### What the promise covers

Some provisional items are also reached through a stable name. Where both rows apply, the provisional one will take precedence: the methods a `p.ChatStore` adapter must provide, the browser side of `p.component`, `p.QueryUnavailable`, the `columns=` configuration option on `p.table`, the fields served by `/metrics` and behaviour specific to BigQuery are provisional.

| Level | Contents | Rule |
|---|---|---|
| Stable | `import palier as p`; the names in `palier.__all__` with their documented parameters, methods and attributes; the commands `init`, `run`, `docs`, `theme` and `export html` with their documented options; the `[ui]`, `[sources]` and `[warehouses]` keys of `palier.toml`; the operator settings in [operations](OPERATIONS.md#settings); the `/health`, `/ready` and `/metrics` routes | Incompatible changes only in a major version |
| Provisional | `palier.chat_adapters`, which follows third-party formats; the browser contract of `p.component`; the `p.ChatStore` protocol (SQLite files carry `PRAGMA user_version = 1`); `p.QueryUnavailable`; the `columns=` option of `p.table`; the `palier demo` command; BigQuery support; `palier.design`; metric and telemetry field names | May change in a minor version, with a release note |
| Internal | Every other module, including `palier.reactive`, `palier.ui` and `palier.dataset`; names starting with `_`; the other HTTP routes and the WebSocket protocol; checkpoint and wire formats; the page's HTML structure and CSS classes; internal settings | No compatibility promise |

A fix for a defect or a security problem may change behaviour that contradicts the documentation. The release notes state when that happens.

### Versions and deprecation

- Patch versions fix; minor versions add without breaking the stable level; major versions may break it.
- New public APIs start at the Provisional level for at least one minor cycle of real-world use before moving to Stable, unless a documented exception states otherwise.
- A stable item is deprecated in at least one minor release before removal in a major one, with a release note naming the replacement, and a `DeprecationWarning` where code can raise one.
- A security fix may skip that step, with an explanation.
- A release that requires action from users adds a section to [Migration](MIGRATION.md).
- Dropping a Python version or a platform is announced one minor release ahead.

### Supported versions

Fixes go to the latest 1.x release only, without backports. No response or correction time is promised.

### Reporting

- Ordinary defects: an issue on the source repository, with the Palier version, platform, and a reproduction using made-up data.
- Security: use GitHub Private Vulnerability Reporting as described in [SECURITY.md](../SECURITY.md). Do not open a public issue with exploit details.

### Contributing

One topic per change, with a test that fails without it. Code and tests in English; user guides in English and French. Review before merge.

### Maintenance and handover

To avoid depending on one person:

1. Name the maintainers in the repository.
2. Keep a second owner on both the source repository and the PyPI project.
3. When ownership or the repository moves, update the trusted publisher on PyPI (owner, repository, workflow file) before the next tag.
4. Protect release tags.
5. Have the new maintainer build and check the wheels with the continuous integration workflow, which does not publish, before their first release.

## Deciding whether to upgrade

This works without any policy above.

1. Read the [release notes](../CHANGELOG.md) and [Migration](MIGRATION.md).
2. Check that a wheel exists for your platform and install it in a new environment, as in [operations](OPERATIONS.md#install-from-a-wheel-file), **without pointing `current` at it yet**.
3. Compare the two API references. Save the script below as `compare_api.py`:

```python
import json
import sys

old, new = (json.load(open(path, encoding="utf-8"))["signatures"] for path in sys.argv[1:3])
for name in sorted(old.keys() | new.keys()):
    if old.get(name) != new.get(name):
        print(f"{name}: {old.get(name, '(absent)')} -> {new.get(name, '(absent)')}")
```

```sh
/srv/palier/current/bin/palier docs --json > current.json
/srv/palier/releases/candidate-2/bin/palier docs --json > candidate.json
python3 compare_api.py current.json candidate.json
```

No output means the listed signatures match. It says nothing about behaviour, class attributes, commands or settings. Nor does it list the methods of the `p.ChatStore` protocol: if you wrote an adapter, run its tests against the new release.

4. Run your own tests. Export your app from both environments with the same parameters and `--strict`, and compare the figures.
5. Keep the previous environment until you no longer need to [roll back](OPERATIONS.md#roll-back).

## Limits to know before adopting

- A Palier script is trusted code: there is no sandbox. See [trust boundaries](THREAT_MODEL.md).
- Sessions live in the server's memory: a restart loses them, and instances do not share them.
- Shutdown gives admitted commands limited time to finish, not a guarantee that writes complete. See [stop and upgrade](OPERATIONS.md#stop-and-upgrade).
- Capacity and fixed budgets are listed under [limits and quotas](OPERATIONS.md#limits-and-quotas).
