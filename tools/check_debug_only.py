#!/usr/bin/env python3
"""Audit and verify debug-only checks (`assert` in Python, `debug_assert*!` in Rust).

Inspired by `antt/tools/debug-only-places/places.py` (Rattle #10).
Every debug-only assertion (stripped under `python -O` or `cargo --release`) in
production code must be inventoried in `docs/DEBUG_ONLY_CHECKS.md` with its exact
location, count, class, and worst-case behavior when compiled out.

Modes:
  --list   Print current inventory from source files
  --check  Verify `docs/DEBUG_ONLY_CHECKS.md` matches the source 100% (exit 0/1)
  --cases  Run in-memory positive & negative self-tests (exit 0/1)
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOC = ROOT / "docs" / "DEBUG_ONLY_CHECKS.md"
VALID_CLASSES = frozenset({"A", "B", "C", "D"})

_DEBUG_ASSERT_RE = re.compile(r"\bdebug_assert(?:_eq|_ne)?\s*!")
_RUST_FN_RE = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_RUST_CFG_TEST_RE = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")
_RUST_MOD_TESTS_RE = re.compile(r"\bmod\s+tests\b")


def scan_python_source(source: str, rel_path: str) -> dict[tuple[str, str], int]:
    """Count `ast.Assert` statements per `(rel_path, enclosing_item)`."""
    tree = ast.parse(source, filename=rel_path)
    counts: Counter[tuple[str, str]] = Counter()

    def walk(node: ast.AST, stack: list[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            next_stack = [*stack, node.name]
            for child in ast.iter_child_nodes(node):
                walk(child, next_stack)
            return
        if isinstance(node, ast.Assert):
            item = ".".join(stack) if stack else "<module>"
            counts[(rel_path, item)] += 1
        for child in ast.iter_child_nodes(node):
            walk(child, stack)

    walk(tree, [])
    return dict(sorted(counts.items()))


def _strip_rust_comments_and_strings(source: str) -> str:
    """Replace comments and string literals with spaces while preserving line structure and braces."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        # Line comment //
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Block comment /* ... */ (supports Rust nested block comments)
        if ch == "/" and nxt == "*":
            depth = 1
            out.append("  ")
            i += 2
            while i < n and depth > 0:
                if source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                else:
                    out.append("\n" if source[i] == "\n" else " ")
                    i += 1
            continue
        # Raw string r#"..."# or br#"..."#
        if ch in ("r", "b"):
            start = i
            j = i + 1
            if ch == "b" and j < n and source[j] == "r":
                j += 1
            if (ch == "r" or (j > i + 1)) and j < n:
                hashes = 0
                while j < n and source[j] == "#":
                    hashes += 1
                    j += 1
                if j < n and source[j] == '"':
                    j += 1
                    end_seq = '"' + ("#" * hashes)
                    end_idx = source.find(end_seq, j)
                    if end_idx != -1:
                        seg = source[start : end_idx + len(end_seq)]
                        out.append("".join("\n" if c == "\n" else " " for c in seg))
                        i = end_idx + len(end_seq)
                        continue
        # Normal double-quoted string
        if ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c == '"':
                    out.append(" ")
                    i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
            continue
        # Char literal like '\'' or '{' (avoid Rust lifetimes like `'a`)
        if ch == "'":
            if i + 2 < n and source[i + 1] != "\\" and source[i + 2] == "'":
                out.append("   ")
                i += 3
                continue
            if i + 3 < n and source[i + 1] == "\\" and source[i + 3] == "'":
                out.append("    ")
                i += 4
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def scan_rust_source(source: str, rel_path: str) -> dict[tuple[str, str], int]:
    """Count `debug_assert*!` invocations per `(rel_path, enclosing_fn_or_file)` excluding test code."""
    cleaned = _strip_rust_comments_and_strings(source)
    if re.match(r"^\s*#!\[\s*cfg\(\s*test\s*\)\s*\]", cleaned):
        return {}
    counts: Counter[tuple[str, str]] = Counter()

    brace_depth = 0
    skip_until_depth: int | None = None
    pending_test_block = False
    pending_fn_name: str | None = None
    fn_stack: list[tuple[int, str]] = []

    for line in cleaned.splitlines():
        if skip_until_depth is None:
            if _RUST_CFG_TEST_RE.search(line) or _RUST_MOD_TESTS_RE.search(line):
                pending_test_block = True
            fn_m = _RUST_FN_RE.search(line)
            if fn_m and not pending_test_block:
                pending_fn_name = fn_m.group(1)

        # Evaluate asserts on this line before closing braces if we are not inside a test block.
        # Handle inline braces on the same line (e.g. `#[cfg(test)] mod tests { debug_assert!(x); }`).
        pos = 0
        while pos < len(line):
            next_open = line.find("{", pos)
            next_close = line.find("}", pos)
            next_semi = line.find(";", pos)

            # Find earliest brace/semi token
            candidates = [idx for idx in (next_open, next_close, next_semi) if idx != -1]
            chunk_end = min(candidates) if candidates else len(line)
            chunk = line[pos:chunk_end]

            if skip_until_depth is None and not pending_test_block:
                hits = _DEBUG_ASSERT_RE.findall(chunk)
                if hits:
                    item = fn_stack[-1][1] if fn_stack else "<file>"
                    counts[(rel_path, item)] += len(hits)

            if not candidates:
                break

            tok = line[chunk_end]
            if tok == "{":
                brace_depth += 1
                if pending_test_block and skip_until_depth is None:
                    skip_until_depth = brace_depth - 1
                    pending_test_block = False
                    pending_fn_name = None
                elif pending_fn_name is not None and skip_until_depth is None:
                    fn_stack.append((brace_depth, pending_fn_name))
                    pending_fn_name = None
            elif tok == "}":
                if fn_stack and fn_stack[-1][0] == brace_depth:
                    fn_stack.pop()
                brace_depth = max(0, brace_depth - 1)
                if skip_until_depth is not None and brace_depth <= skip_until_depth:
                    skip_until_depth = None
            elif tok == ";":
                if pending_test_block and skip_until_depth is None:
                    # e.g. `#[cfg(test)] mod tests;`
                    pending_test_block = False
                if pending_fn_name is not None:
                    # e.g. trait signature `fn foo();`
                    pending_fn_name = None
            pos = chunk_end + 1

    return dict(sorted(counts.items()))


def scan_repo(root: Path = ROOT) -> dict[tuple[str, str], int]:
    """Scan all production Python (`python/palier/**/*.py`) and Rust (`server/src/**/*.rs`) files."""
    counts: dict[tuple[str, str], int] = {}

    palier_dir = root / "python" / "palier"
    if palier_dir.is_dir():
        for path in sorted(palier_dir.rglob("*.py")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            for key, cnt in scan_python_source(path.read_text(encoding="utf-8"), rel).items():
                counts[key] = counts.get(key, 0) + cnt

    rust_dir = root / "server" / "src"
    if rust_dir.is_dir():
        for path in sorted(rust_dir.rglob("*.rs")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            for key, cnt in scan_rust_source(path.read_text(encoding="utf-8"), rel).items():
                counts[key] = counts.get(key, 0) + cnt

    return dict(sorted(counts.items()))


def parse_inventory_markdown(text: str) -> tuple[dict[tuple[str, str], tuple[int, str, str]], list[str]]:
    """Parse the `| File | Item | Count | Class | Worst case ... |` table from markdown."""
    entries: dict[tuple[str, str], tuple[int, str, str]] = {}
    errors: list[str] = []
    in_table = False

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped.startswith("|"):
            if in_table:
                in_table = False
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 5:
            continue
        if cells[0].lower() == "file" and cells[1].lower() == "item" and cells[2].lower() == "count":
            in_table = True
            continue
        if not in_table:
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue

        file_path = cells[0].strip("`")
        item = cells[1].strip("`")
        count_raw = cells[2].strip("`")
        cls = cells[3].strip("`")
        worst = cells[4].strip()

        if file_path.lower() in ("(none)", "none", "—", "-"):
            continue
        try:
            count = int(count_raw)
            if count <= 0:
                raise ValueError("count must be positive")
        except ValueError:
            errors.append(f"line {lineno}: invalid Count {count_raw!r} for {file_path}:{item}")
            continue
        if cls not in VALID_CLASSES:
            errors.append(f"line {lineno}: invalid Class {cls!r} (expected one of {sorted(VALID_CLASSES)})")
        if not worst:
            errors.append(f"line {lineno}: empty Worst case description for {file_path}:{item}")
        key = (file_path, item)
        if key in entries:
            errors.append(f"line {lineno}: duplicate inventory row for {file_path}:{item}")
            continue
        entries[key] = (count, cls, worst)

    return entries, errors


def compare_inventory(
    actual: dict[tuple[str, str], int],
    doc_text: str,
) -> list[str]:
    """Compare live scan counts against `docs/DEBUG_ONLY_CHECKS.md` table; return list of drift errors."""
    documented, parse_errors = parse_inventory_markdown(doc_text)
    errors = list(parse_errors)

    for key, actual_count in sorted(actual.items()):
        if key not in documented:
            errors.append(
                f"undocumented debug-only check: {key[0]} :: {key[1]} (count={actual_count})"
            )
            continue
        doc_count, _cls, _worst = documented[key]
        if actual_count != doc_count:
            errors.append(
                f"stale count for {key[0]} :: {key[1]}: code has {actual_count}, doc lists {doc_count}"
            )

    for key, (doc_count, _cls, _worst) in sorted(documented.items()):
        if key not in actual:
            errors.append(
                f"stale doc entry (0 in code): {key[0]} :: {key[1]} (doc lists {doc_count})"
            )

    return errors


def run_cases() -> int:
    """In-memory positive and negative self-tests for scanner & inventory comparator."""
    failures: list[str] = []

    py_src = (
        "def ok():\n"
        "    return 1\n\n"
        "class Engine:\n"
        "    def step(self, x):\n"
        "        assert x is not None\n"
        "        assert x > 0\n"
        "        return x\n"
    )
    py_counts = scan_python_source(py_src, "python/palier/demo.py")
    if py_counts != {("python/palier/demo.py", "Engine.step"): 2}:
        failures.append(f"case 1 (py scan) unexpected: {py_counts}")

    rs_src = (
        "// debug_assert!(ignored_in_line_comment);\n"
        "/* debug_assert_eq!(1, 2); */\n"
        "fn prod_fn(x: usize) {\n"
        "    let _s = \"debug_assert!(ignored_in_string)\";\n"
        "    debug_assert!(x > 0);\n"
        "}\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    #[test]\n"
        "    fn t() {\n"
        "        debug_assert_eq!(1, 1);\n"
        "    }\n"
        "}\n"
    )
    rs_counts = scan_rust_source(rs_src, "server/src/demo.rs")
    if rs_counts != {("server/src/demo.rs", "prod_fn"): 1}:
        failures.append(f"case 2 (rust scan) unexpected: {rs_counts}")

    combined = {**py_counts, **rs_counts}
    synced_doc = (
        "| File | Item | Count | Class | Worst case in release / python -O |\n"
        "| --- | --- | ---: | :---: | --- |\n"
        "| `python/palier/demo.py` | `Engine.step` | 2 | A | TypeError immediately on next line |\n"
        "| `server/src/demo.rs` | `prod_fn` | 1 | B | Bounds check panics safely |\n"
    )
    if compare_inventory(combined, synced_doc) != []:
        failures.append("case 3 (synced doc) reported unexpected drift")

    # Negative case: unlisted assert
    missing_doc = (
        "| File | Item | Count | Class | Worst case in release / python -O |\n"
        "| --- | --- | ---: | :---: | --- |\n"
        "| `server/src/demo.rs` | `prod_fn` | 1 | B | Bounds check panics safely |\n"
    )
    miss_errs = compare_inventory(combined, missing_doc)
    if not any("undocumented debug-only check" in e for e in miss_errs):
        failures.append(f"case 4 (missing assert) failed to detect drift: {miss_errs}")

    # Negative case: stale count
    stale_count_doc = synced_doc.replace("| 2 |", "| 1 |")
    stale_errs = compare_inventory(combined, stale_count_doc)
    if not any("stale count" in e for e in stale_errs):
        failures.append(f"case 5 (stale count) failed to detect drift: {stale_errs}")

    # Negative case: removed assert still documented
    extra_row_doc = synced_doc + "| `python/palier/gone.py` | `old_fn` | 1 | A | None |\n"
    extra_errs = compare_inventory(combined, extra_row_doc)
    if not any("stale doc entry" in e for e in extra_errs):
        failures.append(f"case 6 (stale doc entry) failed to detect drift: {extra_errs}")

    if failures:
        for msg in failures:
            print(f"FAIL: {msg}", file=sys.stderr)
        return 1
    print("check_debug_only --cases: 6/6 passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_debug_only.py",
        description="Inventory and verify debug-only assertions (`assert` / `debug_assert*!`).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="list all debug-only assertions in production code")
    mode.add_argument("--check", action="store_true", help="verify docs/DEBUG_ONLY_CHECKS.md is 100% synchronized")
    mode.add_argument("--cases", action="store_true", help="run in-memory negative & positive self-tests")
    parser.add_argument("--doc", type=Path, default=DEFAULT_DOC, help="path to DEBUG_ONLY_CHECKS.md")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root to scan")

    args = parser.parse_args(argv)

    if args.cases:
        return run_cases()

    actual = scan_repo(args.root)
    if args.list:
        if not actual:
            print("(no debug-only assertions found in production code)")
            return 0
        for (rel_path, item), cnt in actual.items():
            print(f"{rel_path}\t{item}\t{cnt}")
        return 0

    if not args.doc.is_file():
        print(f"check_debug_only: inventory doc not found: {args.doc}", file=sys.stderr)
        return 1
    errors = compare_inventory(actual, args.doc.read_text(encoding="utf-8"))
    if errors:
        for err in errors:
            print(f"DRIFT: {err}", file=sys.stderr)
        return 1
    total = sum(actual.values())
    print(f"check_debug_only --check: OK ({len(actual)} item(s), {total} assertion(s) synchronized)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
