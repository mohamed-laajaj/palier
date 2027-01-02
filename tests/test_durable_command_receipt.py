"""Verify public QueryUnavailable export, monotonic button binding, and durable SQLite receipts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import palier as p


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
    assert epoch_a1.endswith(":1")

    # Transition A -> B -> A must produce strictly distinct monotonic binding values (same mount, increasing epoch).
    app.update(app.prepare({"k:target": "B"}))
    app.settle()
    epoch_b = button_props()["binding"]
    assert epoch_b.endswith(":2")

    app.update(app.prepare({"k:target": "A"}))
    app.settle()
    epoch_a2 = button_props()["binding"]
    assert epoch_a2.endswith(":3")
    assert len({epoch_a1, epoch_b, epoch_a2}) == 3


def test_queued_button_binding_changes_across_conditional_view_remount_on_same_key(mount):
    """Regression: swapping two buttons sharing key= inside @p.view must never collide on binding."""
    app, ops = mount(
        """
        import palier as p

        which = p.select("Branch", ["A", "B"], key="which")

        @p.command
        def buy(item):
            return f"bought:{item}"

        @p.view
        def action():
            if which() == "A":
                p.button("Buy A", command=buy, args=("A",), queue=True, key="buy")
            else:
                p.button("Buy B", command=buy, args=("B",), queue=True, key="buy")
        """
    )
    app.settle()

    def buy_binding() -> str:
        return next(op["props"]["binding"] for op in reversed(ops) if op.get("id") == "k:buy" and op.get("op") == "set")

    binding_a = buy_binding()
    app.update(app.prepare({"k:which": "B"}))
    app.settle()
    binding_b = buy_binding()

    assert binding_a != binding_b, f"remounted button collided on binding {binding_a!r}"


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
    """Reference pattern: durable business idempotency via ctx.intent_id + UNIQUE(intent) across sessions."""
    db_path = tmp_path / "bookings.sqlite3"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "CREATE TABLE bookings (workshop TEXT NOT NULL, seat INTEGER NOT NULL, "
            "intent TEXT NOT NULL UNIQUE, PRIMARY KEY (workshop, seat))"
        )
        db.commit()

    script = f"""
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
                    row = con.execute(
                        "SELECT workshop, seat FROM bookings WHERE intent = ?",
                        (ctx.intent_id,),
                    ).fetchone()
                    return f"recovered:{{row[0]}}:{{row[1]}}" if row else "conflict"
            return f"booked:{{workshop}}:{{seat}}"

        p.button("Book", command=book, args=("Python", 1), key="book")
        p.text(p.derived(lambda: book.result() or "none"))
    """

    # 1. Session 1 commits the booking with a fixed intent_id.
    app1, ops1 = mount(script)
    app1.settle()
    assert not [op for op in ops1 if op.get("kind") == "error"], ops1
    app1.update(app1.prepare({"k:book": True}, intent="intent-abc-123"))
    app1.settle()
    status1 = next(op["props"]["body"] for op in reversed(ops1) if op.get("kind") == "text" and op.get("op") == "set")
    assert status1 == "booked:Python:1"

    # 2. Simulate full disconnect + fresh session retrying the same intent_id through Palier.
    app2, ops2 = mount(script)
    app2.settle()
    assert not [op for op in ops2 if op.get("kind") == "error"], ops2
    app2.update(app2.prepare({"k:book": True}, intent="intent-abc-123"))
    app2.settle()
    status2 = next(op["props"]["body"] for op in reversed(ops2) if op.get("kind") == "text" and op.get("op") == "set")
    assert status2 == "recovered:Python:1"

    with closing(sqlite3.connect(db_path)) as con:
        rows = con.execute("SELECT workshop, seat, intent FROM bookings").fetchall()
    assert rows == [("Python", 1, "intent-abc-123")]
    assert len(rows) == 1
