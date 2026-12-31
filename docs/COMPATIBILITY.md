# Compatibility, releases and support

[Français](fr/COMPATIBILITY.md) · [Migration](MIGRATION.md) · [Operations](OPERATIONS.md) · [Trust boundaries](THREAT_MODEL.md)

This page keeps two things apart:

- **Stated today**: what the repository and its packages already declare.
- **Proposed**: a policy for the 1.x line that the maintainer has **not adopted**. Do not rely on it as a commitment.

Nothing here is a warranty or a service level. The [Apache 2.0 license](../LICENSE) applies, including its disclaimer of warranty and liability.

## Stated today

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

- Binary wheels: macOS on Apple silicon, Windows x86-64, Linux x86-64 (`manylinux_2_28`, glibc 2.28 or newer).
- Elsewhere: build from source with Rust. No wheel is published for Linux on ARM, musl or Intel Macs.
- The continuous integration workflow is configured for Python 3.11 on Ubuntu, macOS and Windows, with browser runs in Chromium and WebKit on Linux. This describes its configuration, not the result for a given release. Firefox is not part of those runs.
- BigQuery support is tested with a simulated SDK, not against Google Cloud. See [remote tables](REMOTE_TABLES.md#bigquery).

### Migration, contributions and publication

- [Migrating to Palier 1.0](MIGRATION.md) covers development builds and earlier prototypes. Palier is not a drop-in Streamlit runtime.
- To work on the source, follow [development](../README.md#development).
- Section 5 of the license applies to contributions: unless you state otherwise, what you submit for inclusion is under the same license.
- The release workflow is designed for a `v*` tag matching the version in `pyproject.toml`. The same commit must qualify and the distributions must pass verification before trusted publishing. Account permissions and configuration are external.

### Not stated

The project declares no stable or experimental API list, no deprecation rule, no supported-version window, no list of maintainers and **no private channel for security reports**. Do not publish exploit details, secrets or personal data in a public place.

## Proposed 1.x policy, not adopted

### What the promise would cover

Some provisional items are also reached through a stable name. Where both rows would apply, the provisional one would take precedence: the methods a `p.ChatStore` adapter must provide, the browser side of `p.component`, the fields served by `/metrics` and behaviour specific to BigQuery would all be provisional.

| Level | Contents | Proposed rule |
|---|---|---|
| Stable | `import palier as p`; the names in `palier.__all__` with their documented parameters, methods and attributes; the commands `init`, `run`, `docs`, `theme` and `export html` with their documented options; the `[ui]`, `[sources]` and `[warehouses]` keys of `palier.toml`; the operator settings in [operations](OPERATIONS.md#settings); the `/health`, `/ready` and `/metrics` routes | Incompatible changes only in a major version |
| Provisional | `palier.chat_adapters`, which follows third-party formats; the browser contract of `p.component`; the `p.ChatStore` protocol and the SQLite layout, which has no schema version; BigQuery support; `palier.design`; metric and telemetry field names | May change in a minor version, with a release note |
| Internal | Every other module, including `palier.reactive`, `palier.ui` and `palier.dataset`; names starting with `_`; the other HTTP routes and the WebSocket protocol; checkpoint and wire formats; the page's HTML structure and CSS classes; internal settings | No compatibility promise |

A fix for a defect or a security problem may change behaviour that contradicts the documentation. The release notes would say so.

### Versions and deprecation

- Patch versions fix; minor versions add without breaking the stable level; major versions may break it.
- A stable item would be deprecated in at least one minor release before removal in a major one, with a release note naming the replacement, and a `DeprecationWarning` where code can raise one.
- A security fix may skip that step, with an explanation.
- A release that requires action from users would add a section to [Migration](MIGRATION.md).
- Dropping a Python version or a platform would be announced one minor release ahead.

### Supported versions

Fixes would go to the latest 1.x release only, without backports. No response or correction time is promised.

### Reporting

- Ordinary defects: an issue on the source repository, with the Palier version, platform, and a reproduction using made-up data.
- Security: enable private vulnerability reporting on the repository and name it in a `SECURITY.md`. **This is not done by this page.** Until a private channel exists, a public issue may only ask for a private contact, without any technical detail.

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
