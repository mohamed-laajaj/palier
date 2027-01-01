# Table exports and XLSX cell types

[Français](fr/REPORTS.md) · [SQL tables beyond 100,000 rows](REMOTE_TABLES.md) · [Reactive guide](REACTIVITY.txt)

For an in-memory table, exports follow the active search and sort, not the checked rows. For SQL grids, see [remote tables](REMOTE_TABLES.md).

## Replacing an HTML report

Use `p.table(data.limit(5000))` for SQL, without `remote=True`, `remote="auto"` or automatic paging options. `--max-table-rows` limits the HTML payload per table (default 5000), not the SQL query. For DuckDB `TIMESTAMP_NS` infinities, see the [XLSX restrictions](REMOTE_TABLES.md#duckdb).

`palier export html` writes a regular file beside the destination, then renames it into place. A failed write leaves the previous report intact. Both the directory and an existing report must be writable. A symbolic link keeps pointing to the updated target; other hard links still open the previous report.

On POSIX, replacement keeps the owner and ordinary permission bits. If the original group cannot be restored (for example after moving a file from a shared folder), the new file can keep the directory’s default group **only if** group and other permissions match, as in `0600` or `0644`. Otherwise the export fails and the old report remains intact. Choose a new output path or, if appropriate, use `chgrp` to assign the report to a group you belong to.

The new file does not inherit the old inode's extended attributes or custom access rules. Use a protected directory and check any additional permissions before distributing the report. An abrupt process kill can leave a `.palier-export-*.tmp` file containing report data. Once no export is running, remove any such remnants from that directory.

## Default XLSX cell-type contract

XLSX worksheets are streamed with DEFLATE compression (ZIP64 Data Descriptors), cutting file size by roughly an order of magnitude while keeping constant server memory.

A price such as `9007199254740993.07` is a text cell by default, not a rounded number. The table describes the file and how openpyxl reads it, not how a spreadsheet will display it. For zoned timestamps, the file includes an offset or UTC, not the time zone name. A historical offset with seconds (for example `Europe/Paris` before 1911) is written in UTC (`Z`): the instant is exact, but the calendar day can differ from local time.

| Arrow type | OOXML cell (`sheet1.xml`) | `openpyxl` `data_type` / Python type | Behavior and precision tradeoff |
|---|---|---|---|
| `Int8`…`Int32`, `UInt8`…`UInt32` | Numeric (`<v>`, default `n`) | `'n'` / `int` | Exact native numeric cell. |
| `Int64`, `UInt64` with `\|v\| < 10^15` | Numeric (`<v>`, default `n`) | `'n'` / `int` | Safe within Excel's 15-significant-digit limit. |
| `Int64`, `UInt64` with `\|v\| >= 10^15` | Text (`t="inlineStr"`) | `'s'` / `str` | Exact decimal digits (e.g. `9007199254740993`, `-(2^63)`, `2^64 - 1`) instead of Excel rounding past 15 digits. |
| `Float16`, `Float32`, `Float64` (finite) | Numeric (`<v>`, default `n`) | `'n'` / `int` or `float` | Approximate. Spreadsheet precision and range limits still apply. |
| `Float16`, `Float32`, `Float64` (`NaN`, `±inf`) | Text (`t="inlineStr"`) | `'s'` / `str` | Literal `"NaN"`, `"inf"` or `"-inf"` (OOXML numeric cells cannot store non-finite floats). |
| `Boolean` | Boolean (`t="b"`, `1` / `0`) | `'b'` / `bool` | Native Excel boolean. |
| `Null` or null cell in any column | Cell omitted | `'n'` / `None` | Empty cell in XLSX; empty field in CSV. |
| `Utf8`, `LargeUtf8`, `Utf8View` | Text (`t="inlineStr"`) | `'s'` / `str` | Leading `=` stays literal text (never `<f>`), whitespace uses `xml:space="preserve"`, XML control characters are escaped as `_xHHHH_`. |
| `Decimal128`, `Decimal256` | Text (`t="inlineStr"`) | `'s'` / `str` | Exact base-10 digits and trailing scale (e.g. `12.500000`, `9007199254740993.07`) without IEEE-754 rounding. |
| `Date32` | Text (`t="inlineStr"`) | `'s'` / `str` | ISO 8601 `YYYY-MM-DD`, preserving dates before 1900 (e.g. `1850-06-15`) and avoiding Excel's 1900-02-29 leap-year bug. |
| `Timestamp` (naive, UTC, named timezone) | Text (`t="inlineStr"`) | `'s'` / `str` | ISO 8601 preserving sub-second fractions and explicit UTC (`Z`) or a whole-minute offset (`+01:00`, `+02:00`), which Excel serial dates cannot represent. |
| `Time32`, `Time64` | Text (`t="inlineStr"`) | `'s'` / `str` | ISO 8601 wall-clock time (`09:15:30`, `23:59:59.500`). |
| `Dictionary(keys, values)` | Inherits `values` cell kind | Same as `values` | The same size limits apply to encoded integers; strings (`"00123"`), decimals and dates stay text. |
| `Binary`, `List`, `Struct` | Text (`t="inlineStr"`) | `'s'` / `str` | Formatted text (hex for binary). Prefer CSV or explicit SQL projection for large nested values. |

## Working with text decimals, dates, and CSV formulas

Spreadsheet sums and date groups may ignore text. Choose the appropriate representation before using the exported figures.

Choose the approach that fits your workflow:

1. **Keep authoritative totals in Palier.** Compute KPIs, grouped totals and reconciliation checks with `p.data(...)` or SQL measures rather than re-summing an exported sheet.
2. **Use native Excel types when downstream sheets expect dates or sums.** Pass `excel_types="native"` on `p.download(..., format="xlsx", excel_types="native")` to write post-1900 `Date32` values as Excel serial dates (`numFmtId="14"`) and bounded `Decimal` values (`|v| < 10^15`) as numeric cells, while keeping pre-1900 dates, timestamps, and wide decimals exact as text.
3. **Neutralize spreadsheet formulas in CSV exports when cells contain untrusted text.** By default, CSV preserves exact raw strings for round-trip data pipelines; opening an untrusted CSV directly in Excel can execute cells starting with `=`, `+`, `-`, `@`, tab or carriage return. Pass `safe_formulas=True` on `p.download(..., format="csv", safe_formulas=True)` to prefix such cells with a leading apostrophe (`'`).
4. **Raw file downloads.** `p.download("Download", data=raw_bytes, filename="report.json", mime="application/json")` also accepts `bytes`, `str`, a zero-argument callable or a `Signal` to download arbitrary session-scoped files without mounting a table.

## Verification from a checkout

With `palier-server` built and `openpyxl` installed:

```sh
python -m pytest tests/test_xlsx_contract.py tests/test_xlsx_streaming.py
```
