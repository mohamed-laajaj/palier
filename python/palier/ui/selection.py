"""Translate versioned positions on the wire into session-local logical selections."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..dataset import Selection
from ..reactive import Derived, State
from ..row_ids import RowIds
from .screen import Control, Props, current


@dataclass
class Domain:
    props: Props
    keys: Sequence[Any]

    def locate(self, keys: tuple[Any, ...]) -> dict[Any, int]:
        if not keys:
            return {}
        if isinstance(self.keys, RowIds):
            found: dict[Any, int] = self.keys.lookup(keys)
            return found
        wanted = set(keys)
        return {key: i for i, key in enumerate(self.keys) if key in wanted}


@dataclass(frozen=True)
class Match:
    selected: Selection[Any]
    rows: tuple[int, ...]


def linked(
    kind: str, build: Callable[[], Domain], *, key: str | None, span: int | None,
    bind: State[Selection[Any]] | None = None,
    filter_inputs: frozenset[int] = frozenset(),
) -> tuple[str, Derived[Selection[Any]]]:
    domain = Derived(build)
    requested = State(Selection[Any]()) if bind is None else bind
    single = kind == "chart"

    def keys(choice: Selection[Any]) -> tuple[Any, ...]:
        if not isinstance(choice, Selection) or choice.empty != "all" or (single and len(choice) > 1):
            raise ValueError("A linked chart expects a Selection with at most one key and empty='all'.")
        return choice.keys

    if bind is not None:
        if not isinstance(bind, State):
            raise TypeError("bind requires a writable selection state.")
        keys(bind.peek())

    def decode(raw: Any) -> Selection[Any]:
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("selection"), dict)
            or "rows" not in raw["selection"]
        ):
            raise ValueError("Missing row selection.")
        if domain.status != "ready" or domain._stale:
            raise ValueError("Selection unavailable.")
        active = domain.peek()
        if raw.get("data_version") != active.props["data_version"]:
            raise ValueError("Stale selection.")
        selection = raw["selection"]
        rows = selection["rows"]
        if (
            not isinstance(rows, list)
            or (single and len(rows) > 1)
            or selection.get("columns")
            or selection.get("cells")
            or any(type(i) is not int or not 0 <= i < len(active.keys) for i in rows)
        ):
            raise ValueError("Invalid row selection.")
        return Selection(tuple(active.keys[i] for i in sorted(set(rows))))

    # A category is a filter, not a row position. An absent category stays
    # active until cleared: falling back to the national total is misleading.
    # Table highlights instead follow surviving row IDs. Reconcile both in
    # the current pull, without a second write or a transient publication.
    last_intent = -1
    retained: tuple[Any, ...] = ()

    def reconcile() -> Match:
        nonlocal last_intent, retained
        active, incoming = domain(), keys(requested())
        wanted = incoming if last_intent != requested.version else retained
        positions = active.locate(wanted)
        retained = wanted if single else tuple(v for v in wanted if v in positions)
        last_intent = requested.version
        return Match(Selection(retained), tuple(sorted(positions.values())))

    match = Derived(reconcile)

    def render(fields: Props) -> Props:
        active: Domain = fields["domain"]
        chosen: Match = fields["match"]
        # The Arrow content is only needed on a new domain. A selection echo
        # refers to the same Rust table and must not serialize or retain the IPC.
        props = active.props.copy()
        if kind == "dataframe":
            props["blob"] = active.props.pop("blob", None)
        elif chosen.selected and not chosen.rows:
            props["missing_selection"] = str(chosen.selected.keys[0])
        props["selection_mode"] = "single-row" if single else "multi-row"
        props["value"] = {"selection": {"rows": list(chosen.rows)}}
        return props

    control = Control(requested, decode, keys, False, replayable=False)
    ident = current().element(
        kind, {"domain": domain, "match": match}, key=key, span=span, control=control, render=render,
        filter_inputs=filter_inputs,
    )
    if single:
        selection = Derived(lambda: requested())
        current().chart_filters[ident] = (requested.id, selection.id)
        return ident, selection
    return ident, Derived(lambda: match().selected)
