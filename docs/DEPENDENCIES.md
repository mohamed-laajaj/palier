# Choosing a Python environment

[Français](fr/DEPENDENCIES.md) · [Configuration](CONFIGURATION.md)

Palier requires Python 3.11 or later. The prebuilt server targets macOS on Apple silicon, Linux (manylinux x86-64 and ARM64/aarch64) and Windows on x86-64. Other targets require a source build and are not part of this test matrix.

## What is checked

- The main CI jobs run the Python and Rust suites on Python 3.11 on Ubuntu x86-64, macOS Apple silicon and Windows x86-64, plus Chromium and WebKit journeys on Linux. Wheel installation is checked separately on all four binary targets (including Linux ARM64).
- Two Linux jobs exercise selected data, SDK and HTML export paths: pinned direct dependencies on Python 3.11 and current versions on Python 3.13. Both jobs must pass for release qualification.
- The resolver checks for binary wheels of the PyArrow floor for Python 3.11 through 3.15 on all four targets, and of the combined floor on 3.11. Resolution is not a native execution test. A newer interpreter can require newer versions of optional dependencies.

## Upgrading an existing environment

- Base and inline scripts: use PyArrow 26.0.1 or later to exclude the affected range of [GHSA-9v8h-qqgm-4m35](https://github.com/advisories/GHSA-9v8h-qqgm-4m35). Remove incompatible pins in lockfiles and PEP 723 comments. Palier asks uv to resolve the script and the minimum together. With `--no-uv`, without uv, or with an explicit override such as `tool.uv.override-dependencies`, check the installed version yourself. An override can bypass the minimum.
- If NumPy is already installed, upgrade it to 2.0 or later. PyArrow 26.0.1 fails to import with NumPy 1.x even when the installer reports no conflict. A base installation does not need NumPy.
- BigQuery: use google-cloud-bigquery 3.35 or later. With 3.34.0 the first page could be returned instead of the requested offset. The storage extra still requires 3.47 or later. SDK tests use local responses, not a cloud project.
- Development: use NumPy 2 or later and pandas 2.2.2 or later together for binary compatibility, and pytest 9.0.3 or later (see [GHSA-6w46-j5rx-g56g](https://github.com/advisories/GHSA-6w46-j5rx-g56g)). The `dev` extra also installs Hatchling for tests that import the wheel hook. These packages are not base requirements.

## Reproduce the floor checks

From the repository in a clean Python 3.11 environment with uv, run:

```sh
python tools/native/check_profiles.py --check-contract --check-wheels
uv pip install --only-binary=:all: -r tools/native/profiles/floor.txt
uv pip install --no-deps -e .
uv pip check
python tools/native/check_profiles.py --smoke
```

The floor file pins direct dependencies, not every transitive package. Test the BigQuery Storage extra in a separate environment using `tools/native/profiles/bigquery-storage-floor.txt`; its SDK floor differs from that of the default client.
