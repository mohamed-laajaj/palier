"""The operations guides stay in step with the settings and commands they describe."""

import inspect
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import palier as p
import pytest
from palier import diagnostics
from palier.cli import main

ROOT = Path(__file__).resolve().parents[1]
GUIDES = [ROOT / "docs/OPERATIONS.md", ROOT / "docs/fr/OPERATIONS.md"]
SETTING = re.compile(r"(?<![A-Za-z0-9_])PALIER_[A-Z0-9_]+")


def _names(*paths: Path) -> set[str]:
    # Rust unit-test modules invent settings on purpose (typo detection): not the product.
    out: set[str] = set()
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if text.lstrip().startswith("#![cfg(test)]"):
            continue
        out.update(SETTING.findall(text.split("#[cfg(test)]\nmod ", 1)[0]))
    return out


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
    for language in ("sh", "nginx"):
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


def _block(guide: Path, marker: str) -> str:
    return next(block for block in _blocks(guide, "python") if marker in block)


def _journal_lines(capsys, monkeypatch) -> list[str]:
    """Lines written by the product itself for failures whose messages hold a secret."""
    clock = iter((0.0, 1.0, 100.0, 101.0))
    monkeypatch.setattr(diagnostics, "monotonic", lambda: next(clock))

    def grouped():
        raise ExceptionGroup("S3CRET", [ValueError("S3CRET")]) from KeyError("S3CRET")

    def raised_elsewhere():
        json.loads("S3CRET")

    journal = diagnostics.Journal()
    for fail, repeats in ((grouped, 3), (raised_elsewhere, 1)):
        try:
            fail()
        except (ExceptionGroup, ValueError) as error:
            failure = diagnostics.trace(error)
        for _ in range(repeats):  # the third one is written with the count of the silent one
            journal.record(failure.reference, failure.line)
    return capsys.readouterr().err.splitlines()


def _server_lines() -> list[str]:
    """Every supervision message of the server, with a secret where an error text goes."""
    sources = ((ROOT / "server/src" / name).read_text(encoding="utf-8") for name in ("app.rs", "main.rs"))
    shipped = "".join(source.split("#[cfg(test)]\nmod ", 1)[0] for source in sources)
    lines = []
    for template in re.findall(r'eprintln!\(\s*"(palier: [^"]*)"', shipped):
        line = re.sub(r"\{(slot|peer)\}", "1", template).replace("{}", "PALIER_TYPO")
        line = re.sub(r"\{(error|err)\}", "S3CRET detail", line)
        if line == "palier: warning: {warning}":
            # Never copy the free-form suffix, even for known auth modes.
            modes = re.findall(r'"(PALIER_AUTH_MODE=(?:none on|jwt with) [^"]+)"', shipped)
            assert len(modes) == 2
            lines.extend(line.format(warning=mode.splitlines()[0] + " S3CRET") for mode in modes)
            continue
        assert "{" not in line, f"decide what the guide may copy from: {template}"
        lines.append(line)
    assert len(lines) >= 10
    return lines


def _startup_lines(capsys, monkeypatch, tmp_path) -> list[str]:
    app = tmp_path / "app.py"
    app.write_text("", encoding="utf-8")
    for settings in ({"PALIER_WATCH": "S3CRET"}, {"PALIER_ISOLATE_SESSIONS": "0", "PALIER_RUN_TIMEOUT_S": "30"}):
        with monkeypatch.context() as scope:
            for name, value in settings.items():
                scope.setenv(name, value)
            with pytest.raises(SystemExit) as refused:
                main(["run", str(app)])
            assert refused.value.code != 0
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("palier run:")]
    assert len(lines) == 2 and "S3CRET" in lines[0]
    return lines


UNSAFE = [  # forms a pattern-based redaction let through, and what an app can print
    "GET /ws?sid=0123456789abcdef0123456789abcdef&region=North",
    "GET /table/0123456789abcdef0123456789abcdef/r1/export?format=csv",
    "Authorization: Bearer header.payload.signature",
    "Cookie: theme=dark; palier_token=header.payload.signature",
    "X-Palier-Proxy-Secret: synthetic-proxy-value",
    "RuntimeError: refused user=demo password=synthetic-pw host=db",
    "postgresql://demo:synthetic-pw@db.example.test/sales",
    '{"sid":"01234567","user":"alice@example.test","ms":3}',
    "api_key: synthetic-key, contact alice@example.test",
    "DB_PASSWORD=S3CRET", "PALIER_PROXY_SECRET=S3CRET", "API_KEY=S3CRET", "passwd=S3CRET",
    "Authorization: Basic S3CRET==", 'password="two S3CRET"', "Cookie: palier_token=S3CRET",
    "postgresql://demo:S3CRET@db.example.test/sales", "RuntimeError: refused S3CRET",
    "Traceback (most recent call last):", '  File "app.py", line 2, in <module> # S3CRET',
    "anything the app prints about alice@example.test S3CRET",
]


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_shared_log_keeps_known_lines_only(guide, tmp_path, capsys, monkeypatch):
    journal = _journal_lines(capsys, monkeypatch)
    startup = _startup_lines(capsys, monkeypatch, tmp_path)
    server = _server_lines()
    assert len(journal) == 3 and "more since the last line" in journal[1] and "(raised at " in journal[2]
    script = tmp_path / "share_log.py"
    script.write_text(_block(guide, "KEEP = ["), encoding="utf-8")
    log = tmp_path / "palier.log"
    spoof = "palier: E-0000000A ValueError at S3CRET.py:1 in S3CRET"
    log.write_text("\n".join([*journal, *startup, *server, spoof, *UNSAFE]) + "\n", encoding="utf-8")
    done = subprocess.run([sys.executable, str(script), str(log)], capture_output=True, encoding="utf-8", check=True)
    shared = done.stdout.splitlines()
    assert "S3CRET" not in done.stdout and "alice" not in done.stdout
    assert all(value not in done.stdout for value in ("synthetic-", "payload", "01234567", "region=North", "theme=dark"))
    assert shared[:3] == [" ".join(line.split()[:2]) for line in journal]
    assert shared.pop() == "palier: E-0000000A"
    assert shared[3:5] == ["palier run: invalid PALIER_SETTING", "palier run: conflicting configuration"]
    assert len(shared) == len(journal) + len(startup) + len(server)
    assert all(source.startswith(copy) for copy, source in zip(shared[5:], server, strict=True))
    assert done.stderr.strip() == f"{len(UNSAFE)} line(s) left out"


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_fixed_limits_match_the_product(guide):
    text = guide.read_text(encoding="utf-8")
    sessions = (ROOT / "server/src/session.rs").read_text(encoding="utf-8")
    cap = re.search(r"const MAX_WS_PER_SESSION: usize = (\d+);", sessions)[1]
    assert re.search(rf"^\| WebSockets [^|]+\| {cap} \|", text, re.MULTILINE)
    upload = inspect.signature(p.upload).parameters["max_bytes"].default
    body = re.search(r"client_max_body_size (\d+)m;", _blocks(guide, "nginx")[0])
    assert body and int(body[1]) << 20 >= upload  # nginx stops at 1 MiB unless told otherwise


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
@pytest.mark.parametrize(("settings", "locale"), (("", "en"), ('[ui]\nlocale = "fr"\n', "fr")))
def test_final_check_announces_what_the_page_shows(guide, settings, locale, tmp_path, mount):
    if settings:
        (tmp_path / "palier.toml").write_text(settings, encoding="utf-8")
    _, ops = mount(_blocks(guide, "python")[0])
    assert next(op["locale"] for op in ops if op["op"] == "page") == locale  # decides the decimal mark
    check = next(line for line in guide.read_text(encoding="utf-8").splitlines() if line.startswith("4. ") and "€" in line)
    assert "175.00 € (175,00 € " in check and '`[ui] locale = "fr"`' in check


@pytest.mark.parametrize("guide", GUIDES, ids=("en", "fr"))
def test_operator_traps_are_named(guide):
    lines = guide.read_text(encoding="utf-8").splitlines()
    for words in (("kill -9", "Address already in use", "`palier-server`"),
                  ("`uv`", "`SIGTERM`", "`palier run`", "`--no-uv`"),
                  ("`TMPDIR`", "`upload_dir`")):
        assert any(all(word in line for word in words) for line in lines), words


def test_backup_recipe_keeps_rows_still_in_the_write_ahead_log(tmp_path):
    script = tmp_path / "backup_chat.py"
    script.write_text(_block(GUIDES[0], "database.backup"), encoding="utf-8")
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
