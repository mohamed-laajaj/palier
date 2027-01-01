"""Bind stable wire identities to signals; materialize only dirty leaves."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .._cleanup import finish_all
from ..config import Project
from ..dataset.parquet import source_revision
from ..design import Theme, load_theme, theme_to_payload
from ..diagnostics import declared, public_message, report
from ..reactive import Owner, ReactiveError, Runtime, Signal, State, observe
from ..reactive.owner import current_owner
from ..user import UserContext
from ..validation import _numeric_scalar
from ._modules import AppModule
from .jobs import Broker, Jobs
from .recovery import Recovery
from .urls import UrlBindings

if TYPE_CHECKING:
    from .chat import ChatHub
    from .extras import UploadedFile

Props = dict[str, Any]
_active: ContextVar[Screen | None] = ContextVar("palier_screen", default=None)


def current() -> Screen:
    screen = _active.get()
    if screen is None or current_owner().runtime is not screen.runtime:
        raise ReactiveError("Mount this app with palier run app.py.")
    return screen


@dataclass(frozen=True)
class Control:
    state: State[Any]
    decode: Callable[[Any], Any]
    encode: Callable[[Any], Any]
    disabled: bool
    replayable: bool = True


@dataclass(frozen=True)
class TableRoot:
    version: int
    ref: str
    keys: Sequence[Any]


class Screen:
    def __init__(
        self,
        project: Project,
        inspect: bool,
        watch_file: Callable[[Path], None],
        *,
        user: UserContext,
        broker: Broker,
        wake: Callable[[], None],
        exporting: bool = False,
    ) -> None:
        self.project, self.inspect, self.watch_file = project, inspect, watch_file
        self.exporting = exporting
        self.module: AppModule | None = None
        self.studio = None if exporting else os.environ.get("PALIER_STUDIO_ORIGIN")
        self.runtime = Runtime()
        self.jobs = Jobs(self.runtime, user, broker, wake)
        self.chat: ChatHub | None = None
        self.chat_emit: Callable[[Props], int | None] = lambda _: None
        self.parents = ["main"]
        self.page: Props | None = {"title": "Palier", "layout": "centered", "locale": project.locale}
        self.pages: tuple[str, ...] = ()
        self.page_labels: dict[str, str] = {}
        self.locale = project.locale
        self.ids: set[str] = set()
        self._indices = count()
        self.prefix: tuple[int, ...] = ()
        self._published: set[str] = set()
        self._removed: dict[str, None] = {}
        self.controls: dict[str, Control] = {}
        self.owners: dict[str, Owner] = {}
        self.chart_filters: dict[str, tuple[int, int]] = {}
        self._filter_views: dict[str, tuple[frozenset[int], Props | None]] = {}
        self._links_changed = False
        self.kinds: dict[str, str] = {}
        self.urls = UrlBindings(self)
        self.recovery = Recovery()
        self.form: str | None = None
        self.forms: dict[str, dict[str, str]] = {}
        self.submits: dict[str, tuple[str, Any]] = {}
        self.uploads: dict[str, Callable[[str, UploadedFile], None]] = {}
        self.assets: dict[str, tuple[bytes, str, str | None]] = {}
        self._element_assets: dict[str, str] = {}
        self._resident_assets: set[str] = set()
        self.commands: dict[str, Callable[[str], Callable[[], None]]] = {}
        self.bindings: dict[State[Any], list[tuple[Owner, Callable[[Any], Any]]]] = {}
        self.bound_defaults: list[Control] = []
        self._dirty: dict[str, Callable[[], Props]] = {}
        self._invalidators: dict[str, Callable[[], None]] = {}
        self._url_states: set[State[Any]] = set()
        self._tables: dict[str, str] = {}
        self.results: dict[str, Any] = {}
        self.renew: dict[str, Callable[[], None]] = {}
        self.sources: dict[State[Any], Path] = {}
        self.notices: list[Props] = []
        self.table_roots: dict[str, TableRoot] = {}
        self.fatal: BaseException | None = None  # why this screen can no longer be served
        self._closed = False

    @property
    def french(self) -> bool:
        return self.locale.split("-")[0] == "fr"

    def file_version(self, path: Path) -> State[Any]:
        version = State(source_revision(path))
        self.sources[version] = path
        current_owner()._bindings.callback(self.sources.pop, version, None)
        return version

    def changed_files(self) -> dict[State[Any], Any]:
        return {
            version: revision for version, path in self.sources.items()
            if (revision := source_revision(path)) != version.peek()
        }

    def theme_payload(self, theme: Theme | str | None) -> Props:
        spec = (self.project.theme or "default") if theme is None else theme
        if self.studio and theme is None:
            spec = os.environ.get("PALIER_STUDIO_ORIGINAL", spec)
        design, path = load_theme(spec, root=Path(self.project.root))
        if path is not None:
            self.watch_file(path)
        payload = theme_to_payload(design)
        if self.studio:
            payload["studio"] = {"origin": self.studio, "explicit": theme is not None}
        return payload

    @contextmanager
    def mount(self, parent: Owner | None = None, *, path: str = "", island: str = "") -> Iterator[Owner]:
        token = _active.set(self)
        previous, self.bound_defaults = self.bound_defaults, []
        try:
            scope = self.runtime.initial_mount() if parent is None else self.runtime.mount(parent=parent)
            with scope as owner:
                if island:
                    owner.island = island
                self.recovery.begin(owner, path)
                yield owner
                if not owner.island:
                    self.recovery.apply(self, owner)
                # Apps without p.page inherit too. Resolve only the winning theme, once.
                if parent is None and (self.project.theme or self.studio) and self.page is not None and "design_theme" not in self.page:
                    self.page["design_theme"] = self.theme_payload(None)
                # Validate within this branch's error boundary, after *all*
                # siblings have registered. A pending correction is validated
                # against every binding by the menu and again at publication.
                if self.bound_defaults:
                    pending = self.runtime.unsettled()
                    for control in self.bound_defaults:
                        if control.state not in pending:
                            control.encode(control.state.peek())
        finally:
            self.bound_defaults = previous
            _active.reset(token)

    def failure(self, error: BaseException) -> None:
        """Replace what could not be mounted, without saying why on the visitor's side."""
        report(error, self.element("error", {"body": public_message(error, french=self.french)}))

    def reserve(self) -> tuple[int, ...]:
        return (*self.prefix, next(self._indices))

    def stage_asset(
        self,
        ref: str,
        content: bytes,
        *,
        mime: str = "text/javascript",
        filename: str | None = None,
    ) -> None:
        """Queue an asset blob unless this session already retains it on the server."""
        if ref not in self._resident_assets:
            self.assets[ref] = (content, mime, filename)

    def _retire(self, ref: str) -> None:
        handle = self.results.pop(ref, None)
        if handle is not None:
            handle.retire()
        if ref and ref not in self._tables.values():
            self.jobs.broker.release_table(ref, self.jobs.scope)

    def is_suspended(self, ident: str) -> bool:
        owner = self.owners.get(ident)
        return owner is not None and owner.suspended

    def _invalidate_links(self) -> None:
        self._links_changed = True

    def _filter_sources(self, ident: str, inputs: frozenset[int]) -> list[str]:
        # A shared dimension offers one active chart, never the state itself.
        links = {state: chart for chart, (state, selection) in self.chart_filters.items()
                 if chart != ident and not self.is_suspended(chart)
                 and (state in inputs or selection in inputs)}
        return list(links.values())

    def active_bindings(self, state: State[Any]) -> list[Callable[[Any], Any]]:
        return [encode for owner, encode in self.bindings.get(state, ()) if not owner.suspended]

    def _remove(self, ident: str) -> None:
        self.ids.discard(ident)
        self._dirty.pop(ident, None)
        self._invalidators.pop(ident, None)
        table_ref = self._tables.pop(ident, "")
        self.renew.pop(ident, None)
        self.table_roots.pop(ident, None)
        self._element_assets.pop(ident, None)
        self.commands.pop(ident, None)
        self.forms.pop(ident, None)
        self.submits.pop(ident, None)
        self.kinds.pop(ident, None)
        if self.chart_filters.pop(ident, None) is not None:
            self._invalidate_links()
        self._filter_views.pop(ident, None)
        owner = self.owners.pop(ident, None)
        control = self.controls.pop(ident, None)
        if control is not None and owner is not None:
            bindings = self.bindings.get(control.state)
            if bindings is not None:
                try:
                    bindings.remove((owner, control.encode))
                except ValueError:
                    pass
                if not bindings:
                    self.bindings.pop(control.state, None)
        if ident in self._published:
            self._published.remove(ident)
            self._removed[ident] = None
        self._retire(table_ref)

    def element(
        self,
        kind: str,
        props: Props,
        *,
        key: str | None = None,
        span: int | None = None,
        control: Control | None = None,
        action: bool = False,
        render: Callable[[Props], Props] | None = None,
        filter_inputs: frozenset[int] = frozenset(),
        asset: str | None = None,
    ) -> str:
        order = self.reserve()
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError("Expected a non-empty key.")
        span = _numeric_scalar(span)
        if span is not None and (type(span) is not int or not 1 <= span <= 12):
            raise ValueError("span must be an integer between 1 and 12.")
        ident = f"k:{key}" if key is not None else f"v:{order[-1]}"
        owner = current_owner() if (self.prefix or control is not None) else None
        island = owner.island if (self.prefix and owner is not None) else None
        if island:
            ident = f"b:{island}:{ident}"
            if control is not None:
                props["replayable"] = False
                control = Control(control.state, control.decode, control.encode, control.disabled, False)
        if ident in self.ids:
            raise ValueError(f"Duplicate key: {key!r}.")
        self.ids.add(ident)
        if asset is not None:
            self._element_assets[ident] = asset
        if owner is not None:
            self.owners[ident] = owner
        if self.prefix and owner is not None:
            owner._bindings.callback(self._remove, ident)
        if not self.exporting and (filter_inputs or (kind == "chart" and control is not None)):
            self._invalidate_links()
            if filter_inputs:
                self._filter_views[ident] = (filter_inputs, None)
            if self.prefix and owner is not None:
                owner.on_suspend(self._invalidate_links)
                owner.on_resume(self._invalidate_links)
        if control is not None and owner is not None:
            if self.form is not None:
                if "menu" in props or kind not in ("selectbox", "multiselect", "toggle", "text_input", "text_area", "date_input", "date_range", "number_input", "slider"):
                    raise ValueError("Use simple, static fields inside p.form.")
                fields = self.forms[self.form]
                field = key or props["label"]
                if field in fields.values():
                    raise ValueError("Use distinct field names in p.form.")
                fields[ident] = field
                props["form"] = self.form
                props["replayable"] = False
                control = Control(control.state, control.decode, control.encode, control.disabled, False)
            self.controls[ident] = control
            self.kinds[ident] = kind
            self.bindings.setdefault(control.state, []).append((owner, control.encode))
        base = {
            "op": "set",
            "id": ident,
            "parent": self.parents[-1],
            "order": list(order),
            "widget": action or control is not None,
            "kind": kind,
        }
        sources = {k: v for k, v in props.items() if isinstance(v, Signal)}
        branch = current_owner() if self.inspect and self.prefix else None
        place = declared() if sources else ""

        def materialize() -> Props:
            try:
                if any(signal.status == "pending" for signal in sources.values()):
                    # Preserve the shape and static label, never a previous result
                    # or the value of an unresolved input.
                    result: Props = {"body": "Chargement…" if self.french else "Loading…", "target": kind}
                    label = props.get("label", props.get("title"))
                    if isinstance(label, str):
                        result["label"] = label
                    if asset is not None:
                        result["asset_ref"] = asset
                    op = {**base, "kind": "spinner", "widget": False, "props": result}
                else:
                    values = {**props, **{k: signal.peek() for k, signal in sources.items()}}
                    result = render(values) if render else values
                    if island and kind == "chart" and result.get("zoom_group"):
                        result = {**result, "zoom_group": f"b:{island}:{result['zoom_group']}"}
                    if filter_inputs and self.chart_filters and not self.exporting:
                        links = self._filter_sources(ident, filter_inputs)
                        if links:
                            result["filter_sources"] = links
                    if any(source._stale for source in sources.values()):
                        result["_stale"] = True
                    op = {**base, "props": result}
            except Exception as exc:  # noqa: BLE001 - a bad formula replaces only its own leaf
                report(exc, ident, shown=place)
                result = {"body": public_message(exc, french=self.french)}
                if asset is not None:
                    result["asset_ref"] = asset
                op = {**base, "kind": "error", "widget": False, "props": result}
            if span is not None:
                result["span"] = span
            if self.inspect and (sources or branch):
                ids = list(dict.fromkeys(source.id for source in sources.values()))
                owner = branch
                while owner is not None:
                    ids.extend(i for i in owner.guards if i not in ids)
                    owner = owner.parent
                if ids:
                    result["_inspect_node"] = ids[0] if len(ids) == 1 else ids
            return op

        def invalidate() -> None:
            self._dirty[ident] = materialize

        self._invalidators[ident] = invalidate
        invalidate()
        # The scheduler defers the first pull until all siblings have declared
        # their domains and measures, just as on a later remount.
        for source in dict.fromkeys(sources.values()):
            observe(source, invalidate, pending=True)
        return ident

    def changes(self) -> Iterator[Props]:
        yield from self.notices
        self.notices.clear()
        live_assets = set(self._element_assets.values())
        for name, (content, mime, filename) in self.assets.items():
            if name in live_assets and name not in self._resident_assets:
                asset_op: Props = {"op": "asset", "ref": name, "mime": mime, "blob": content}
                if filename is not None:
                    asset_op["filename"] = filename
                yield asset_op
                self._resident_assets.add(name)
        self.assets.clear()
        self._resident_assets &= live_assets
        for ident in self._removed:
            if ident in self._dirty and self.kinds.get(ident) == "slider" and ident.startswith("k:"):
                # A keyed slider rebuilt in a view can update its domain in place.
                continue
            yield {"op": "del", "id": ident}
        self._removed.clear()
        if self.page is not None:
            yield {"op": "page", **self.page}
            self.page = None
        # A leaf bound to several signals is serialized once, after the batch.
        # Keep url_bound accurate on sibling controls sharing a State when a
        # URL binding is mounted or removed dynamically.
        url_states = {ctrl.state for ctrl, _ in self.urls.fields.values()}
        changed_url_states = url_states ^ self._url_states
        if changed_url_states:
            for ident, ctrl in self.controls.items():
                if ctrl.state in changed_url_states and ident in self._published and ident not in self._dirty:
                    self._invalidators[ident]()
            self._url_states = url_states
        for ident, materialize in self._dirty.items():
            op = materialize()
            if ident in self.controls and self.controls[ident].state in url_states:
                op["props"]["url_bound"] = True
            if op["kind"] in ("download_button", "image") and isinstance(op["props"].get("ref"), str):
                ref = op["props"]["ref"]
                self._element_assets[ident] = ref
                if ref in self.assets and ref not in self._resident_assets:
                    content, mime, filename = self.assets.pop(ref)
                    asset_op = {"op": "asset", "ref": ref, "mime": mime, "blob": content}
                    if filename is not None:
                        asset_op["filename"] = filename
                    yield asset_op
                    self._resident_assets.add(ref)
            self._published.add(ident)
            self.table_roots.pop(ident, None)
            previous = self._tables.get(ident, "")
            new_ref = op["props"].get("ref") if op["kind"] == "dataframe" else None
            if op["kind"] == "dataframe" and op["props"].get("remote"):
                props = op["props"]
                self._tables[ident] = props["ref"]
                self.results[props["ref"]] = props.pop("_handle")
            elif op["kind"] == "dataframe":
                props = op["props"]
                blob = props.pop("blob")
                root = props.pop("_root", None)
                projected = props.pop("_projected", False)
                if props["ref"] not in self._tables.values():
                    if projected:
                        self.runtime.work.table_slices += 1
                        self.runtime.work.slice_bytes += len(blob)
                        yield {
                            "op": "table_slice",
                            "ref": props["ref"],
                            "blob": blob,
                            "base_table": root.ref,
                            "previous_table": previous,
                        }
                    else:
                        already_resident = (
                            not self.exporting
                            and os.environ.get("PALIER_TABLE_SLICES") == "1"
                            and self.jobs.broker.claim_table(props["ref"], self.jobs.scope)
                        )
                        if already_resident:
                            yield {"op": "table", "ref": props["ref"], "blob": b""}
                        else:
                            raw_blob = blob() if callable(blob) else blob
                            self.runtime.work.table_bytes += len(raw_blob)
                            yield {"op": "table", "ref": props["ref"], "blob": raw_blob}
                self._tables[ident] = props["ref"]
                if root is not None:
                    self.table_roots[ident] = root
            else:
                self._tables.pop(ident, None)
            if previous and previous != new_ref:
                self._retire(previous)
            if ident in self._filter_views:
                # Cache only the emitted envelope, after removing any table IPC or handle.
                self._filter_views[ident] = (self._filter_views[ident][0], op)
            yield op
        if self._links_changed:
            self._links_changed = False
            for ident, (inputs, previous_op) in self._filter_views.items():
                if ident in self._dirty or previous_op is None or self.is_suspended(ident):
                    continue
                if previous_op["kind"] in ("error", "spinner"):
                    continue
                links = self._filter_sources(ident, inputs)
                props = previous_op["props"]
                if links != props.get("filter_sources", []):
                    props = props.copy()
                    if links:
                        props["filter_sources"] = links
                    else:
                        props.pop("filter_sources")
                    op = {**previous_op, "props": props}
                    self._filter_views[ident] = (inputs, op)
                    yield op
        self._dirty.clear()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with finish_all() as step:
            if self.chat is not None:
                step(self.chat.close)
            step(self.runtime.close)
            results = list(self.results.values())
            self.results.clear()
            for result in results:
                step(result.retire)
            step(self.jobs.broker.release_scope_tables, self.jobs.scope)
            step(self.jobs.close)
            step(self.jobs._release_lease)
            if self.chat is not None:
                step(self.chat.jobs.close)
                step(self.chat.jobs._release_lease)
            if self.module is not None:
                step(self.module.close)
                self.module = None
            self.controls.clear()
            self._invalidators.clear()
            self._url_states.clear()
            self.owners.clear()
            self.commands.clear()
            self.bindings.clear()
            self._filter_views.clear()
            self._dirty.clear()
            self._tables.clear()
            self.results.clear()
            self.renew.clear()
            self._published.clear()
            self._removed.clear()
            self.table_roots.clear()
            self._element_assets.clear()
            self._resident_assets.clear()
            self.assets.clear()
