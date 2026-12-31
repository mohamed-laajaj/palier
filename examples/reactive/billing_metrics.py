"""Compare full months from daily regional totals."""

from dataclasses import dataclass, field
from datetime import date

import polars as pl
from sample_invoices import MONTHS, REGIONS

METRICS = {
    "revenue": "Revenue",
    "customers": "Billed customers",
    "units": "Units sold",
    "returns": "Units returned",
}


def integer(n, signed=False, *, french=False):
    return format(n, "+," if signed and n else ",").replace(",", " " if french else ",").replace("-", "−")


def amount(n, key, signed=False, *, french=False):
    return integer(n, signed, french=french) + (" €" if key == "revenue" else "")


def invoice_date(month, day):
    """Never clamp a missing day to the end of the month."""
    try:
        return date(2026, 9 - MONTHS.index(month), day)
    except ValueError:
        return None


@dataclass
class Month:
    name: str
    french: bool = False
    total: dict[str, int] = field(default_factory=dict)
    regions: dict[str, dict[str, int]] = field(default_factory=dict)
    days: dict[int, dict[str, int]] = field(default_factory=dict)

    def add(self, zone, day, values, condition):
        local = self.regions.setdefault(zone, {})
        for key, value in zip(METRICS, values, strict=True):
            local[key] = local.get(key, 0) + value
            if condition is None or condition == zone:
                detail = self.days.setdefault(day, {})
                detail[key] = detail.get(key, 0) + value
                self.total[key] = self.total.get(key, 0) + value

    def value(self, key):
        return amount(self.total[key], key, french=self.french) if self.total else "—"

    def detail(self, selection):
        return self.days.get(selection.keys[0], {}) if selection else self.total


@dataclass
class Summary:
    period: Month
    reference: Month
    zone: str | None
    french: bool = False

    @property
    def reassigned(self):
        # Use the generator rule, not missing values, to detect reassignment.
        return "August 2026" in (self.period.name, self.reference.name)

    def comparable(self, zone):
        return not self.reassigned or zone not in ("Central", "Island")

    def warning(self, key):
        def combined(month):
            return sum(month.regions.get(zone, {}).get(key, 0) for zone in ("Central", "Island"))

        balance = combined(self.period) - combined(self.reference)
        return (
            f"Island : aucune facture en août sous ce libellé. La simulation les rattache au Central. Écart des deux régions réunies : **{amount(balance, key, True, french=self.french)}**."
            if self.french
            else f"Island invoices were assigned to Central in August. Change across both regions: **{amount(balance, key, True, french=self.french)}**."
        )

    def variation(self, key):
        if not self.period.total or not self.reference.total or not self.comparable(self.zone):
            return None
        base = self.reference.total[key]
        change = self.period.total[key] - base
        if not change:
            return "Stable"
        rate = f" · {abs(change) / base:.2%}" if base else ""
        if self.french:
            rate = rate.replace(".", ",").replace("%", " %")
        elif rate == " · 0.00%":
            rate = " · < 0.01%"
        if rate == " · 0,00 %":
            rate = " · < 0,01 %"
        return amount(change, key, signed=True, french=self.french) + rate

    def series(self, key):
        # Align calendar days, not row positions.
        return pl.DataFrame(
            [
                (day, month.name.split()[0], values[key])
                for month in (self.period, self.reference)
                for day, values in month.days.items()
            ],
            orient="row",
            schema={"day": pl.Int32, "month": pl.String, "value": pl.Int64},
        )

    def contributions(self, key):
        """Keep missing values missing. Only the billing balance is additive."""
        units = []
        for zone in REGIONS:
            a = self.period.regions.get(zone, {}).get(key)
            b = self.reference.regions.get(zone, {}).get(key)
            if a is None and b is None:
                continue
            change = (a or 0) - (b or 0)
            rate = round(100 * change / b, 3) if b and a is not None and self.comparable(zone) else None
            units.append((zone, a, b, change, rate))
        return pl.DataFrame(
            units,
            orient="row",
            schema={
                "region": pl.String,
                self.period.name: pl.Int64,
                self.reference.name: pl.Int64,
                "change": pl.Int64,
                "change_pct": pl.Float64,
            },
        ).sort(["change", "region"], descending=[True, False])

    def point(self, key, day):
        a, b = self.period, self.reference
        current, previous = a.days.get(day), b.days.get(day)
        if not self.comparable(self.zone):
            return (
                "Le découpage régional a changé en août. Pas de comparaison journalière pour cette région."
                if self.french
                else "Territories changed in August. Daily comparisons are not available for this region."
            )
        if not current or not previous:
            absent = a if not current else b
            if not invoice_date(absent.name, day):
                return (
                    f"Le jour {day} n’existe pas en {absent.name.lower()}. Pas d’écart journalier."
                    if self.french
                    else f"Day {day} does not exist in {absent.name.lower()}. No daily change."
                )
            return (
                f"Aucune facture le jour {day} en {absent.name.lower()}. Pas d’écart journalier."
                if self.french
                else f"No invoices on day {day} in {absent.name.lower()}. No daily change."
            )
        change = amount(current[key] - previous[key], key, signed=True, french=self.french)
        return (
            f"{a.name.split()[0]} : {amount(current[key], key, french=self.french)} · {b.name.split()[0]} : {amount(previous[key], key, french=self.french)} · écart : **{change}**"
            if self.french
            else f"{a.name.split()[0]} : {amount(current[key], key, french=self.french)} · {b.name.split()[0]} : {amount(previous[key], key, french=self.french)} · change: **{change}**"
        )

    def reading(self, key, parts):
        a, b = self.period, self.reference
        balance = amount(parts["change"].sum(), key, True, french=self.french)
        if self.reassigned:
            return (
                f"**Solde national : {balance}.** Les montants du Central et de la zone Island entrent dans le solde, mais leurs taux ne sont pas comparables."
                if self.french
                else f"**Overall balance: {balance}.** The balance includes Central and Island, but their rates are not comparable."
            )
        if self.zone:
            local = a.total[key] - b.total[key]
            return (
                f"**{self.zone} : {amount(local, key, True, french=self.french)}** · Solde national : {balance}."
                if self.french
                else f"**{self.zone} : {amount(local, key, True, french=self.french)}** · Overall balance: {balance}."
            )
        increases = sum(v for v in parts["change"] if v > 0)
        decreases = sum(v for v in parts["change"] if v < 0)
        if not increases and not decreases:
            return (
                "Aucune variation dans les six régions."
                if self.french
                else "No change in any of the six regions."
            )
        return (
            f"**Solde : {balance}** · Hausses : {amount(increases, key, True, french=self.french)} · Baisses : {amount(decreases, key, True, french=self.french)}"
            if self.french
            else f"**Balance: {balance}** · Increases: {amount(increases, key, True, french=self.french)} · Decreases: {amount(decreases, key, True, french=self.french)}"
        )


def compare(totals, month, reference, segment, region, *, french=False):
    result = Summary(Month(month, french), Month(reference, french), region, french)
    periods = {month: result.period, reference: result.reference}
    for name, date_, zone, type_, *values in totals.select(
        "month", "invoice_date", "region", "segment", *METRICS
    ).iter_rows():
        if name in periods and (segment == "All" or type_ == segment):
            periods[name].add(zone, date_.day, values, region)
    return result
