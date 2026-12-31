"""Original territory is distinct from billing region."""

from dataclasses import dataclass

import polars as pl
from billing_metrics import invoice_date, integer, amount
from sample_invoices import invoices

VIEWS = {
    "reported": "Reported change",
    "correction": "Scope adjustment",
    "constant": "Like-for-like change",
}
TERRITORIES = {"reported": ["Central", "Island"], "correction": ["Island"], "constant": ["Central"]}


def invoice_rows():
    """Same invoices as the dashboard, with their original territories."""
    n = pl.col("units")
    return invoices(territories=True).with_columns(
        pl.when(n == 1)
        .then(pl.lit("1 unit"))
        .when(n <= 3)
        .then(pl.lit("2–3"))
        .when(n <= 5)
        .then(pl.lit("4–5"))
        .when(n <= 9)
        .then(pl.lit("6–9"))
        .when(n <= 15)
        .then(pl.lit("10–15"))
        .otherwise(pl.lit("16–24"))
        .alias("band")
    )


def euros(n, signed=False, *, french=False):
    return amount(n, "revenue", signed, french=french)


@dataclass(frozen=True)
class Entry:
    month: str
    day: int
    territory: str
    band: str
    size: int
    revenue: int


@dataclass
class Investigation:
    period: str
    reference: str
    entries: list[Entry]
    french: bool = False

    @classmethod
    def read(cls, totals, period, reference, *, french=False):
        columns = ("month", "invoice_date", "territory", "band", "invoices", "amount")
        return cls(
            period,
            reference,
            [
                Entry(m, date.day, *values)
                for m, date, *values in totals.select(*columns).iter_rows()
                if m in (period, reference)
            ],
            french,
        )

    def documents(self, reading, band=None, day=None):
        return [
            entry
            for entry in self.entries
            if entry.territory in TERRITORIES[reading]
            and (not band or entry.band == band)
            and (not day or entry.day == day)
        ]

    def change(self, reading):
        # Reverse the reassignment only in the affected month.
        # Keep the original amounts positive in the evidence.
        signed = -1 if reading == "correction" else 1
        return sum(
            entry.revenue * (signed if entry.month == self.period else -signed)
            for entry in self.documents(reading)
        )

    def caption(self, reading):
        if reading == "correction":
            size = sum(document.size for document in self.documents(reading))
            if size == 1:
                return "Island · 1 facture" if self.french else "Island · 1 invoice"
            return (
                (
                    f"Island · {integer(size, french=self.french)} factures"
                    if self.french
                    else f"Island · {integer(size, french=self.french)} invoices"
                )
                if size
                else ("Aucun rattachement" if self.french else "No reassignment")
            )
        base = sum(
            document.revenue for document in self.documents(reading) if document.month == self.reference
        )
        return f"{self.reference.split()[0]} · {euros(base, french=self.french)}"

    def conclusion(self):
        if not self.entries:
            return (
                "Aucune facture sur les deux mois. Élargissez les filtres pour comparer."
                if self.french
                else "No invoices in either month. Broaden the filters to compare."
            )
        change = self.change("constant")
        effect = self.change("correction")
        growth = (
            euros(change, True, french=self.french)
            if change
            else ("aucun écart" if self.french else "no change")
        )
        if not effect:
            return (
                f"**Aucune correction sur cette sélection.** Central : {growth}."
                if self.french
                else f"**No adjustment for this selection.** Central: {growth}."
            )
        return (
            f"**Central seul : {growth}.** En août, le Central inclut {euros(abs(effect), french=self.french)} de factures de la zone Island. La correction les retire du mois d’août."
            if self.french
            else f"**Central alone: {growth}.** In August, Central includes {euros(abs(effect), french=self.french)} in Island invoices. The adjustment removes them from August."
        )

    def trend(self, reading, band):
        documents = self.documents(reading, band)
        amounts = {}
        for entry in documents:
            key = (entry.month, entry.day)
            amounts[key] = amounts.get(key, 0) + entry.revenue
        # Complete population: zero for a calendar day with no invoices.
        # Never invent September 31 or a second adjustment series.
        return pl.DataFrame(
            [
                (day, month.split()[0], amounts.get((month, day), 0))
                for month in (self.period, self.reference)
                if documents and (reading != "correction" or month == "August 2026")
                for day in range(1, 32)
                if invoice_date(month, day)
            ],
            schema={"day": pl.Int32, "month": pl.String, "amount": pl.Int64},
            orient="row",
        )

    def contributions(self, reading):
        # Apply the adjustment sign to the balance, not the underlying revenue.
        totals = {}
        for entry in self.documents(reading):
            value = totals.setdefault(entry.band, [0, 0, 0])
            value[int(entry.month == self.reference)] += entry.revenue
            value[2] += entry.size
        if reading == "correction":
            # Do not present b - a as growth from b to a.
            return pl.DataFrame(
                [(t, n, a + b, b - a) for t, (a, b, n) in totals.items()],
                orient="row",
                schema={
                    "band": pl.String,
                    "invoices": pl.Int64,
                    "august_revenue": pl.Int64,
                    "change": pl.Int64,
                },
            ).sort(["change", "band"], descending=[True, False])
        return pl.DataFrame(
            [(t, a, b, a - b) for t, (a, b, _) in totals.items()],
            orient="row",
            schema={
                "band": pl.String,
                self.period: pl.Int64,
                self.reference: pl.Int64,
                "change": pl.Int64,
            },
        ).sort(["change", "band"], descending=[True, False])
