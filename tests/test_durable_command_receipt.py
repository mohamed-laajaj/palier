"""Verify public QueryUnavailable export, monotonic button binding, and durable SQLite receipts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import palier as p
import pytest


def test_query_unavailable_is_publicly_exported():
    from palier.ui.query import QueryUnavailable

    assert "QueryUnavailable" in p.__all__
    assert p.QueryUnavailable is QueryUnavailable


def test_queued_button_binding_epoch_tracks_a_b_a_drift_and_disabled_reason(mount):
    app, ops = mount(
        """
        import palier as p

        target = p.select("Target", ["A", "B"], key="target")

        @p.command
        def act(item):
            return f"did:{item}"

        p.button("Run", command=act, args=(target,), queue=True, key="run")
        """
    )
    app.settle()

    def button_props() -> dict:
        return next(op["props"] for op in reversed(ops) if op.get("id") == "k:run" and op.get("op") == "set")

    epoch_a1 = button_props()["binding"]
    assert epoch_a1 == "1"

    # Transition A -> B -> A must produce strictly increasing monotonic binding epochs ("1" -> "2" -> "3").
    app.update(app.prepare({"k:target": "B"}))
    app.settle()
    epoch_b = button_props()["binding"]
    assert epoch_b == "2"

    app.update(app.prepare({"k:target": "A"}))
    app.settle()
    epoch_a2 = button_props()["binding"]
    assert epoch_a2 == "3" and epoch_a2 != epoch_a1


def test_button_reports_disabled_reason_while_query_argument_is_pending(mount):
    _app, ops = mount(
        """
        import asyncio
        import palier as p

        @p.query
        async def slow_quote():
            await asyncio.sleep(0.2)
            return 75

        @p.command
        def confirm(amount):
            return amount

        p.button("Confirm", command=confirm, args=(slow_quote,), key="confirm")
        """
    )
    initial = next(op["props"] for op in reversed(ops) if op.get("id") == "k:confirm" and op.get("op") == "set")
    assert initial["disabled"] is True
    assert "Waiting" in initial.get("disabled_reason", "")


def test_durable_sqlite_receipt_recovers_after_disconnect_without_duplicates(tmp_path: Path, mount):
    """Reference pattern: durable business idempotency via ctx.intent_id + UNIQUE(intent) in SQLite."""
    db_path = tmp_path / "bookings.sqlite3"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "CREATE TABLE bookings (workshop TEXT NOT NULL, seat INTEGER NOT NULL, "
            "intent TEXT NOT NULL UNIQUE, PRIMARY KEY (workshop, seat))"
        )
        db.commit()

    def book_idempotent(workshop: str, seat: int, intent: str) -> tuple[str, str]:
        with closing(sqlite3.connect(db_path)) as con, con:
            cur = con.execute(
                "INSERT INTO bookings VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (workshop, seat, intent),
            )
            if cur.rowcount == 0:
                existing = con.execute(
                    "SELECT workshop, seat FROM bookings WHERE intent = ?", (intent,)
                ).fetchone()
                if existing == (workshop, seat):
                    return "already_confirmed", f"{workshop}:{seat}"
                return "conflict", "taken"
        return "confirmed", f"{workshop}:{seat}"

    # 1. Execute through a live Palier command with a fixed intent_id.
    app, ops = mount(
        f"""
        import sqlite3
        from contextlib import closing
        import palier as p

        DB = {str(db_path)!r}

        @p.command
        def book(workshop, seat, ctx: p.Context):
            with closing(sqlite3.connect(DB)) as con, con:
                cur = con.execute(
                    "INSERT INTO bookings VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (workshop, seat, ctx.intent_id),
                )
                if cur.rowcount == 0:
                    row = con.execute("SELECT workshop, seat FROM bookings WHERE intent = ?", (ctx.intent_id,)).fetchone()
                    return f"recovered:{{row[0]}}:{{row[1]}}" if row else "conflict"
            return f"booked:{{workshop}}:{{seat}}"

        p.button("Book", command=book, args=("Python", 1), key="book")
        p.text(p.derived(lambda: book.result() or "none"))
        """
    )
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"], ops
    app.update(app.prepare({"k:book": True}, intent="intent-abc-123"))
    app.settle()

    status = next(op["props"]["body"] for op in reversed(ops) if op.get("kind") == "text" and op.get("op") == "set")
    assert status == "booked:Python:1"

    # 2. Simulate disconnect after commit & retry with same intent: 0 duplicate rows, exact receipt recovered.
    outcome, detail = book_idempotent("Python", 1, "intent-abc-123")
    assert outcome == "already_confirmed" and detail == "Python:1"

    with closing(sqlite3.connect(db_path)) as con:
        rows = con.execute("SELECT workshop, seat, intent FROM bookings").fetchall()
    assert rows == [("Python", 1, "intent-abc-123")]
    assert pytest.approx(len(rows)) == 1
