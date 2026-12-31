"""Open two sessions to try a concurrent reservation. Only local demonstration data."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import palier as p

french = p.locale().startswith("fr")

BASE = Path(__file__).with_name("reservations.palier.sqlite3")
CAPACITY = 20

with closing(sqlite3.connect(BASE)) as db:
    db.execute("""CREATE TABLE IF NOT EXISTS reservations (
        atelier TEXT NOT NULL, place INTEGER NOT NULL, intention TEXT NOT NULL UNIQUE,
        PRIMARY KEY (atelier, place)
    )""")


def count_bookings(workshop: str) -> int:
    with closing(sqlite3.connect(BASE)) as con:
        return con.execute("SELECT COUNT(*) FROM reservations WHERE atelier = ?", (workshop,)).fetchone()[0]


def save(workshop: str, place: int, intent: str) -> tuple[str, str]:
    """Return a tone and a message written for the screen. Exceptions are for the unexpected."""
    with closing(sqlite3.connect(BASE)) as con, con:
        # Write first so a concurrent booking cannot race the receipt lookup.
        booking = con.execute(
            "INSERT INTO reservations VALUES (?, ?, ?) ON CONFLICT DO NOTHING", (workshop, place, intent)
        )
        if booking.rowcount == 0:
            receipt = con.execute("SELECT atelier, place FROM reservations WHERE intention = ?", (intent,)).fetchone()
            if receipt is None:
                return "error", (
                    "Place déjà réservée. Les disponibilités sont à jour, réessayez."
                    if french
                    else "Seat already booked. Availability is up to date, try again."
                )
            if receipt != (workshop, place):
                return "error", (
                    "Cette intention correspond à une autre réservation."
                    if french
                    else "This intent belongs to a different booking."
                )
    return "success", f"{workshop} · Place {place} réservée" if french else f"{workshop} · Seat {place} booked"


p.page(title=("Ateliers" if french else "Workshops"))
p.title(("Réserver un atelier" if french else "Book a workshop"))
workshop = p.select(("Atelier" if french else "Workshop"), ["Python", "SQL"])


@p.query(inputs={"workshop": workshop})
async def taken(workshop: str) -> int:
    return await asyncio.to_thread(count_bookings, workshop)


@p.command(invalidates=[taken])
async def reserve(workshop: str, seat: int, ctx: p.Context) -> tuple[str, str]:
    if not ctx.intent_id or not 1 <= seat <= CAPACITY:
        return "error", ("Réservation invalide." if french else "Invalid booking.")
    return await asyncio.to_thread(save, workshop, seat, ctx.intent_id)


@p.command(invalidates=[taken])
def refresh():
    """Read availability without placing a reservation."""


with p.card(("Disponibilités" if french else "Availability")):
    p.metric(("Places restantes" if french else "Seats left"), p.derived(lambda: CAPACITY - taken()))
    with p.grid(2):
        p.button(
            ("Réserver une place" if french else "Book a seat"),
            command=reserve,
            args=lambda: (workshop(), taken() + 1),
            disabled=lambda: taken() >= CAPACITY,
            variant="primary",
        )
        p.button(("Actualiser" if french else "Refresh"), command=refresh)


    @p.view
    def outcome():
        if reserve.result():
            tone, message = reserve.result()
            p.callout(message, tone=tone)
        else:
            p.text(
                "Aucune réservation effectuée dans cette session."
                if french
                else "No bookings in this session yet."
            )
