# Debug-Only Checks Policy & Inventory

[Français](fr/DEBUG_ONLY_CHECKS.md)

In `palier`, two mechanisms disappear in optimized / release builds:

- Python `assert` statements are stripped when running under `python -O`.
- Rust `debug_assert!`, `debug_assert_eq!`, and `debug_assert_ne!` macros are stripped in `cargo build --release`.

Inspired by `antt/docs/debug-only-checks.md`, every debug-only assertion in production code (`python/palier/**/*.py`; and `server/src/**/*.rs` excluding `#[cfg(test)]` / `mod tests`) **must** be inventoried below and checked automatically by `tools/check_debug_only.py --check`.

## Policy

1. **Never guard soundness, security, or cross-session isolation with a debug-only check.** Any check whose removal could return a wrong cached answer, leak data across sessions, or silently accept invalid input must be an unconditional runtime `if ...: raise ...` (Python) or `assert!` / `Result` error (Rust).
2. **Every remaining debug-only check is classified:**
   - **Class `A`** — Immediate fail-fast / type-narrowing guard: the very next operation fails immediately with a safe exception (`TypeError`, `AttributeError`, bounds panic) if violated; can never produce a silent wrong answer.
   - **Class `B`** — Redundant internal invariant already enforced unconditionally by callers; worst case when stripped is a noisy crash or safe fallback.
   - **Class `C`** — Non-soundness bookkeeping / performance sanity check; worst case is degraded caching or metrics, never wrong output.
   - **Class `D`** — Deliberate hot-path exception where unconditional checking has a measured regression; requires a benchmark citation (currently 0 entries in `palier`).
3. **Zero silent drift:** adding, moving, or removing an `assert` / `debug_assert*!` without updating this table fails `python3 tools/check_debug_only.py --check` (and therefore `scripts/devloop.sh`).

## Inventory

| File | Item | Count | Class | Worst case in release / python -O |
| --- | --- | ---: | :---: | --- |
| `python/palier/reactive/scheduler.py` | `Runtime._retry_guard` | 1 | B | This path already requires a live turn and an owner. With `retry=True`, `_guard_inputs` always returns a projection, even for an empty menu set. Optimized builds still recompute the choices and check the surviving reads. |
| `python/palier/ui/results.py` | `DirectResult.pull` | 1 | A | With no export cursor, the next `anext(None)` raises TypeError before a batch can be returned. |
| `python/palier/ui/remote_postgres.py` | `PostgresResult.open` | 1 | A | A missing key raises AttributeError in `_ident(None)` while building the count query. The non-null and uniqueness checks are unconditional. |
| `python/palier/ui/remote_postgres.py` | `PostgresResult.resolve` | 1 | B | `_bind` rejects empty or unknown key names and `open` requires the key before publishing the result. A missing tie-breaker would fail identifier quoting when ordering the page. |
| `python/palier/ui/spool.py` | `_Writer._append` | 1 | B | Both callers open the output in `_materialize` before appending. The disk budget is checked unconditionally; a missing handle would fail at `write` before publishing a snapshot. |
| `python/palier/ui/spool.py` | `_Writer.finish` | 1 | B | A new snapshot is materialized in a temporary directory before ownership is transferred. A missing directory would break cleanup and leave the disk reservation charged, not change the result. |

## Verification Commands

```bash
python3 tools/check_debug_only.py --list
python3 tools/check_debug_only.py --check
python3 tools/check_debug_only.py --cases
```

## Known Blind Spots of `tools/check_debug_only.py`

- Rust custom macros that wrap or alias `debug_assert*!` are not expanded.
- Python `if __debug__:` branches that do not use an `assert` statement are not counted.
- Two functions with identical qualified names in the same file share a single `(File, Item)` row.
- Dynamically compiled code (`exec` / `compile`) and third-party dependencies are outside the scan scope.
