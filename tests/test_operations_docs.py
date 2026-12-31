"""The operations guides stay in step with the settings and commands they describe."""

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDES = [ROOT / "docs/OPERATIONS.md", ROOT / "docs/fr/OPERATIONS.md"]
SETTING = re.compile(r"(?<![A-Za-z0-9_])PALIER_[A-Z0-9_]+")


def _names(*paths: Path) -> set[str]:
    # Rust unit-test modules invent settings on purpose (typo detection): not the product.
    return {name for path in paths
            for name in SETTING.findall(path.read_text(encoding="utf-8").split("#[cfg(test)]\nmod ", 1)[0])}


def _product() -> set[str]:
    return _names(*(ROOT / "python").rglob("*.py"), *(ROOT / "server/src").rglob("*.rs"), ROOT / "hatch_build.py")


def _blocks(path: Path, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)\n```$", path.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_every_setting_is_documented_and_none_is_stale(guide):
    documented = set(re.findall(r"`(PALIER_[A-Z0-9_]+)`", guide.read_text(encoding="utf-8")))
    product = _product()
    assert not product - documented, "undocumented settings"
    tooling = _names(*(ROOT / "tests").glob("*.py"), *(ROOT / "tools").rglob("*.py"))
    assert not documented - product - tooling, "settings that no longer exist"


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_numeric_server_defaults_match_the_tables(guide):
    source = (ROOT / "server/src/main.rs").read_text(encoding="utf-8")
    defaults = re.findall(r'env_(?:usize|u64|f64_nonneg)_strict\("(PALIER_\w+)", ([0-9_.]+)', source)
    assert len(defaults) >= 8
    text = guide.read_text(encoding="utf-8")
    for name, default in defaults:
        row = re.search(rf"^\| `{name}` \| ([0-9]+)\b", text, re.MULTILINE)
        assert row and int(row[1]) == int(float(default.replace("_", ""))), name


def test_both_languages_give_the_same_commands():
    english, french = GUIDES
    for language in ("sh", "sed", "nginx"):
        assert _blocks(english, language) == _blocks(french, language), language
    assert _blocks(english, "python")[1:] == _blocks(french, "python")[1:]


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_linked_sections_exist(guide):
    def anchors(path: Path) -> set[str]:
        prose = re.sub(r"^```.*?^```$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
        return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
                for title in re.findall(r"^#{1,6} (.+)$", prose, re.MULTILINE)}

    for href in re.findall(r"\]\(([^)]*#[^)]+)\)", guide.read_text(encoding="utf-8")):
        target, anchor = href.split("#", 1)
        linked = (guide.parent / target) if target else guide
        assert anchor in anchors(linked), href


@pytest.mark.skipif(os.name != "posix" or not shutil.which("sed"), reason="the recipe uses POSIX sed")
@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_redaction_recipe_removes_synthetic_secrets(guide, tmp_path):
    rules = tmp_path / "redact.sed"
    rules.write_text(_blocks(guide, "sed")[0] + "\n", encoding="utf-8")
    sid = "0123456789abcdef" * 2
    lines = [
        f"GET /ws?sid={sid}&region=North",
        f"GET /table/{sid}/r1/export?format=csv",
        "Authorization: Bearer header.payload.signature",
        "Cookie: theme=dark; palier_token=header.payload.signature",
        "X-Palier-Proxy-Secret: synthetic-proxy-value",
        "RuntimeError: refused user=demo password=synthetic-pw host=db",
        "postgresql://demo:synthetic-pw@db.example.test/sales",
        '{"sid":"01234567","user":"alice@example.test","ms":3}',
        "api_key: synthetic-key, contact alice@example.test",
    ]
    log = tmp_path / "palier.log"
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    shared = subprocess.run(["sed", "-E", "-f", str(rules), str(log)], capture_output=True, text=True, check=True).stdout
    for secret in (sid, "payload", "synthetic-", "alice"):
        assert secret not in shared, secret
    for context in ("region=North", "format=csv", "theme=dark", "host=db", "db.example.test/sales", '"ms":3'):
        assert context in shared, context


def test_backup_recipe_keeps_rows_still_in_the_write_ahead_log(tmp_path):
    script = tmp_path / "backup_chat.py"
    script.write_text(_blocks(GUIDES[0], "python")[1], encoding="utf-8")
    database, backup = tmp_path / "chat.sqlite3", tmp_path / "backup.sqlite3"
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL").fetchone()
        with writer:
            writer.execute("CREATE TABLE notes (body TEXT)")
            writer.executemany("INSERT INTO notes VALUES (?)", [("one",), ("two",)])
        command = [sys.executable, str(script), str(database), str(backup)]
        done = subprocess.run(command, capture_output=True, text=True, check=True)
        assert done.stdout.strip() == "ok"
        again = subprocess.run(command, capture_output=True, text=True, check=False)
        assert again.returncode != 0  # an existing backup is never overwritten
    finally:
        writer.close()
    copy = sqlite3.connect(backup)
    try:
        assert copy.execute("SELECT count(*) FROM notes").fetchone()[0] == 2
    finally:
        copy.close()
