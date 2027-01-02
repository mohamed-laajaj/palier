"""Compile once per source revision. Mount once on each runner's own thread."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, get_ident
from time import monotonic
from types import CodeType
from typing import Any

from .._cleanup import finish_all
from ..config import Project, load_project
from ..diagnostics import report, with_reference, without_frames
from ..reactive import State
from ..user import UserContext
from ._modules import AppModule
from .jobs import Broker, WorkerLoop
from .screen import Props, Screen

Changes = dict[State[Any], Any] | Callable[[], None]
_LARGE_FRAME_WARN_BYTES = 16 << 20


def _frame_bytes(value: Any) -> int:
    mod = type(value).__module__
    if mod.startswith("polars.") and hasattr(value, "estimated_size"):
        try:
            return int(value.estimated_size())
        except Exception:  # noqa: BLE001 - best-effort diagnostic size check
            return 0
    if mod.startswith("pyarrow.") and hasattr(value, "nbytes"):
        return int(value.nbytes)
    if mod.startswith("pandas.") and hasattr(value, "memory_usage"):
        try:
            usage = value.memory_usage(deep=False)
            return int(usage.sum() if hasattr(usage, "sum") else usage)
        except Exception:  # noqa: BLE001 - best-effort diagnostic size check
            return 0
    return 0


def _warn_large_session_frames(namespace: dict[str, Any]) -> None:
    """In --inspect mode, warn when a session script duplicates a large frame per session."""
    import sys

    from .resource import shared_object_ids

    shared = shared_object_ids()
    for name, value in namespace.items():
        if name.startswith("_") or id(value) in shared:
            continue
        size = _frame_bytes(value)
        if size >= _LARGE_FRAME_WARN_BYTES:
            mib = size / (1024 * 1024)
            print(
                f"palier inspect: top-level '{name}' allocates {mib:.1f} MiB per session; "
                "use p.data('file.parquet') or @p.resource to share read-only data across sessions.",
                file=sys.stderr,
                flush=True,
            )


class _Navigation(dict[State[Any], Any]):
    """A filter edited after Back owns the address, even if it restores the last commit."""


class _HistoryNavigation(dict[State[Any], Any]):
    """Back/Forward without a URL-linked edit: browser history keeps ownership of the URL."""

    def __init__(self, values: dict[State[Any], Any], raw: Props) -> None:
        super().__init__(values)
        self.raw = raw


@contextmanager
def _view_commit(screen: Screen, *, delivering: bool = False) -> Iterator[None]:
    """Any entry point can wake an application formula, not just an input."""
    try:
        yield
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as exc:
        if not screen.runtime.failure:
            if isinstance(exc, Exception):
                if delivering and screen.chat:
                    screen.chat.journal.settle(aborted_batch=True)
                raise
            # An application abort (e.g. sys.exit) cannot leave an interactive
            # but unresponsive screen behind. _flush retires it and reports why.
            screen.runtime.failure = "A view could not be committed. Open a new session."
        screen.fatal = exc


@dataclass(frozen=True)
class Program:
    path: Path
    project: Project
    code: CodeType | None
    error: BaseException | None = None
    broker: Broker = field(default_factory=Broker, compare=False, repr=False)

    @classmethod
    def load(
        cls, path: Path, project: Project | None = None, *, worker: WorkerLoop | None = None,
        read_source: Callable[[Path], str] | None = None,
    ) -> Program:
        project = project or load_project(path)
        try:
            source = read_source(path) if read_source else path.read_text(encoding="utf-8")
            code = compile(source, str(path), "exec", dont_inherit=True)
        except (OSError, UnicodeError, SyntaxError) as exc:
            return cls(path, project, None, without_frames(exc), Broker(worker))
        return cls(path, project, code, broker=Broker(worker))


class ReactiveSession:
    def __init__(
        self,
        program: Program,
        emit: Callable[[Props], int | None],
        *,
        user: UserContext | None = None,
        on_watch_file: Callable[[Path], None] | None = None,
        inspect: bool = False,
        wake: Callable[[], None] | None = None,
        exporting: bool = False,
        restore: Props | None = None,
        query: Props | None = None,
    ) -> None:
        self.program = program
        self.user = user or UserContext()
        self._wake = wake or (lambda: None)
        self._headless = wake is None
        self._watch = on_watch_file or (lambda _: None)
        self._emit = emit
        self._inspect = inspect
        self._exporting = exporting
        self._previous_work: dict[str, int] = {}
        self._last_work: dict[str, int] = {}
        self._mounted = False
        self._cancel = Event()
        self.last_cancelled = False
        self.screen: Screen | None = None
        self._restore = restore if isinstance(restore, dict) else {}
        self._query = query or {}
        self._sent_query: Props = {}
        self._history_params: Props | None = None
        self._edited_since_navigation = False
        self._retired: set[str] = set()
        self._intents: dict[str, None] = {}
        self._archives: list[str] = []

    def _new_screen(self) -> Screen:
        screen = Screen(
            self.program.project,
            self._inspect,
            self._watch,
            user=self.user,
            broker=self.program.broker,
            wake=self._wake,
            exporting=self._exporting,
        )
        screen.chat_emit = self._emit
        return screen

    def _mount(self) -> Screen:
        program = self.program
        screen = self._new_screen()
        screen.urls.initial = self._query.copy()
        screen.recovery.pending = self._restore.copy()
        try:
            with screen.mount():
                if program.code is None:
                    screen.failure(program.error or RuntimeError("No source was compiled."))
                else:
                    screen.module = AppModule(program.code)
                    namespace = screen.module.execute(program.code)
                    screen.recovery.names(namespace)
                    if self._inspect:
                        _warn_large_session_frames(namespace)
            if program.code is not None:
                self._restore = {}
        except (KeyboardInterrupt, GeneratorExit):
            screen.close()
            raise
        except BaseException as exc:  # noqa: BLE001 - report user errors to this session
            # Drop partial output, controls and subscriptions together. A bad
            # script must not kill the worker or prevent a later source reload.
            try:
                screen.close()
            except BaseException as close_exc:  # noqa: BLE001 - preserve initial mount failure; report cleanup error
                report(close_exc)
            screen = self._new_screen()
            screen.failure(exc)
        return screen

    def begin_run(self) -> None:
        """Reset before announcing busy, never after a client can cancel it."""
        self._cancel.clear()

    def run(self) -> None:
        if self.screen is None:
            self.screen = self._mount()
            self._previous_work.clear()
        elif self.screen.jobs.paused:
            with _view_commit(self.screen):
                self.screen.jobs.resume()
        elif self.ready:
            if self.pump_chat():
                self.mount_blocks()
            if self.screen.jobs.ready:
                self.drain()
                return
        self._flush()

    @property
    def ready(self) -> bool:
        return bool(self.screen and (self.screen.jobs.ready or
                                     (self.screen.chat and self.screen.chat.ready.is_set())))

    def pump_chat(self) -> bool:
        """Publish the ordered conversation tail without entering a view pass."""
        hub = self.screen.chat if self.screen else None
        return bool(hub and hub.ready.is_set() and hub.pump())

    def mount_blocks(self) -> None:
        if self.screen and self.screen.chat:
            with _view_commit(self.screen):
                self.screen.chat.commit()
            self._flush()

    @property
    def pending(self) -> bool:
        return bool(self.screen and self.screen.jobs.readers)

    @property
    def paused(self) -> bool:
        return bool(self.screen and self.screen.jobs.paused)

    def replayable(self, values: Props) -> bool:
        if not values or self.screen is None:
            return False
        controls = self.screen.controls
        return all(
            key == "__palier_popstate__"
            or (key in controls and controls[key].replayable and not self.screen.is_suspended(key))
            for key in values
        )

    def drain(self) -> None:
        if self.screen:
            with finish_all() as step:
                step(self._drain_jobs, self.screen)
                step(self._flush)

    @staticmethod
    def _drain_jobs(screen: Screen) -> None:
        with _view_commit(screen, delivering=True):
            screen.jobs.drain()

    def resume(self, query: Props | None) -> None:
        screen = self.screen
        if screen is None or query is None:
            self.run()
            return
        with _view_commit(screen), screen.runtime.batch():
            # A matching URL must not recreate selections and rerun a
            # chargeable SQL query solely because the tab reconnected.
            if any(query.get(k, []) != self._sent_query.get(k, []) for k in screen.urls.fields):
                for state, value in screen.urls.decode(query, reset=True).items():
                    state.set(value)
            for ident, refresh in tuple(screen.renew.items()):
                handle = screen.results.get(screen._tables.get(ident, ""))
                if handle is not None and handle.expired:
                    refresh()
            if screen.jobs.paused:
                screen.jobs.resume()
        # A provisional snapshot deliberately omits the previous URL. Publish
        # canonical values even when the link needed no changes, unless the
        # browser is still sitting on the navigated history entry.
        if query == self._history_params:
            self._flush(sync_url=False)
        else:
            self._history_params = None
            self._flush(sync_url=True)

    def pause(self) -> None:
        if self.screen and self.pending:
            self.screen.jobs.pause()
            self.last_cancelled = True

    def settle(self, timeout: float = 5) -> None:
        """Pump a headless session without a server; finite queries and streams only."""
        end = monotonic() + timeout
        while self.screen:
            chat = self.screen.chat
            if chat and (chat.ready.is_set() or chat.jobs.active):
                chat.ready.wait(max(0, end - monotonic()))
            elif not self.screen.jobs.wait(end - monotonic()):
                break
            if monotonic() > end:
                raise TimeoutError("Asynchronous work is still pending.")
            self.run()

    def prepare(self, values: Props, *, intent: str | None = None) -> Changes:
        """Validate the entire browser event before opening a view transaction."""
        if not values or self.screen is None:
            raise ValueError("Empty event or missing screen.")
        changes: dict[State[Any], Any] = {}
        if len(values) == 1:
            key, raw = next(iter(values.items()))
            if (self.screen.chat and (chat := self.screen.chat.chats.get(key)) is not None
                    and chat.view is not None):
                if self.screen.is_suspended(key):
                    raise ValueError("Unknown or disabled input.")
                if not intent or intent in self._intents:
                    raise ValueError("Malformed or duplicate chat intent.")
                start = chat.prepare(raw, intent)
                self._intents[intent] = None
                if len(self._intents) > 4096:
                    del self._intents[next(iter(self._intents))]
                return start
            if key in self.screen.submits:
                if self.screen.is_suspended(key):
                    raise ValueError("Unknown or disabled input.")
                if not intent or intent in self._intents or not isinstance(raw, dict):
                    raise ValueError("Malformed or duplicate submission.")
                screen = self.screen
                group, command = screen.submits[key]
                fields = screen.forms[group]
                if command.pending.peek() or not raw.keys() <= fields.keys():
                    raise ValueError("Form unavailable.")
                typed = {}
                for ident, field_name in fields.items():
                    ctrl = screen.controls[ident]
                    if ctrl.disabled and ident in raw:
                        raise ValueError("Disabled form field.")
                    v = ctrl.decode(raw[ident]) if ident in raw else ctrl.state.peek()
                    for check in screen.active_bindings(ctrl.state):
                        check(v)
                    if ctrl.state in changes and changes[ctrl.state] != v:
                        raise ValueError("Conflicting fields.")
                    changes[ctrl.state] = typed[field_name] = v

                def submit() -> None:
                    with screen.runtime.batch():
                        for state, value in changes.items():
                            state.set(value)
                    command._dispatch((typed,), intent)

                self._intents[intent] = None
                if len(self._intents) > 4096:
                    del self._intents[next(iter(self._intents))]
                return submit
            if key in self.screen.commands:
                if self.screen.is_suspended(key):
                    raise ValueError("Unknown or disabled input.")
                if raw is not True or not intent or intent in self._intents:
                    raise ValueError("Malformed or duplicate command.")
                dispatch = self.screen.commands[key](intent)
                self._intents[intent] = None
                if len(self._intents) > 4096:
                    del self._intents[next(iter(self._intents))]
                return dispatch
        navigation = {}
        if "__palier_popstate__" in values:
            raw = values["__palier_popstate__"]
            if not isinstance(raw, dict) or not self.replayable(values):
                raise ValueError("Invalid history event.")
            navigation = self.screen.urls.decode(raw, reset=True)
        for key, raw in values.items():
            if key == "__palier_popstate__":
                continue
            control = self.screen.controls.get(key)
            if (
                control is None
                or control.disabled
                or self.screen.is_suspended(key)
                or any(key in fields for fields in self.screen.forms.values())
            ):
                raise ValueError("Unknown or disabled input.")
            value = control.decode(raw)
            if control.state in changes:
                previous = changes[control.state]
                if type(previous) is not type(value) or previous != value:
                    raise ValueError("Conflicting inputs for a single state.")
            changes[control.state] = value
        # A second control bound to this state can have a narrower domain.
        for state, value in changes.items():
            for encode in self.screen.active_bindings(state):
                encode(value)
        if "__palier_popstate__" not in values:
            return changes
        # A filter edited just after Back may have been coalesced with it.
        # Back alone must not be answered: a link may omit a field mounted since, and
        # publishing it again would push a new entry and trap the Back button.
        merged = {**navigation, **changes}
        linked = {control.state for control, _ in self.screen.urls.fields.values()}
        if linked & changes.keys():
            return _Navigation(merged)
        return _HistoryNavigation(merged, values["__palier_popstate__"])

    def update(self, changes: Changes) -> None:
        if self.screen is None:
            raise RuntimeError("The session is not mounted.")
        screen = self.screen
        sync_url = isinstance(changes, _Navigation)
        with _view_commit(screen):
            # A local edit can change a linked menu indirectly via its domain.
            # Compare encoded parameters, never application objects.
            before = (
                screen.urls.params()
                if self._history_params is not None and not isinstance(changes, _HistoryNavigation)
                else None
            )
            if isinstance(changes, _HistoryNavigation):
                self._edited_since_navigation = False
            elif before is not None and (callable(changes) or changes):
                self._edited_since_navigation = True
            if callable(changes):
                changes()
            else:
                if isinstance(changes, _HistoryNavigation):
                    self._history_params = changes.raw
                elif sync_url or (self._history_params is not None and any(
                    control.state in changes for control, _ in screen.urls.fields.values()
                )):
                    self._history_params = None
                    sync_url = True
                with screen.runtime.batch():
                    if screen.jobs.paused:
                        screen.jobs.resume()
                    for state, value in {**screen.changed_files(), **changes}.items():
                        state.set(value)
            if before is not None and screen.urls.params() != before:
                self._history_params = None
        self._flush(sync_url=sync_url)

    def _flush(self, *, sync_url: bool = False) -> None:
        screen = self.screen
        self.last_cancelled = self._cancel.is_set()
        self._mounted = False
        self._last_work = {}
        if screen is None:
            return
        if self.last_cancelled:
            if screen.chat:
                screen.chat.journal.settle(failed=bool(screen.runtime.failure))
            return  # resume publishes the dirty leaves without re-executing the app
        # A file may change before the watcher notices, or even during a
        # scan. Reconcile the entire graph before emitting the first leaf.
        with _view_commit(screen):
            if not screen.runtime.failure and (changed := screen.changed_files()):
                if screen._published:
                    with screen.runtime.batch():
                        for version, stamp in changed.items():
                            version.set(stamp)
                    changed = screen.changed_files()
                if changed:
                    screen.runtime.failure = "Source file changed during read. Reload the application."
        if screen.chat:
            screen.chat.journal.settle(failed=bool(screen.runtime.failure))
        if screen.runtime.failure:
            # Disposal hooks cannot be reversed. Never serve a partial screen.
            # Keep the independent transcript readable if an action's outcome
            # is uncertain. No controls or commands survive on the error page.
            archives = []
            if screen.chat:
                for chat in screen.chat.chats.values():
                    if chat.view and any(entry.actions for entry in chat.entries):
                        chat.archived = True
                        self._archives.append(chat.id)
                        archives.append({"conversation": chat.id, "title": chat.view.title,
                                         "read_only": True, "disabled": True})
            self._retired.update(screen.ids)
            self._retired.update(screen._removed)
            reason, work, fatal = screen.runtime.failure, screen.runtime.work, screen.fatal
            locale = screen.locale
            if screen.french:
                reason = {
                    "A view could not be committed. Open a new session.":
                        "Impossible d’afficher la vue. Ouvrez une nouvelle session.",
                    "Source file changed during read. Reload the application.":
                        "Le fichier source a changé pendant la lecture. Rechargez l’application.",
                }.get(reason, reason)
            if fatal is not None:
                report(fatal)
                reason = with_reference(reason, fatal, french=screen.french)
            try:
                screen.close()
            except BaseException as close_exc:  # noqa: BLE001 - keep fatal incident and replace screen; report cleanup error
                report(close_exc)
            screen = self.screen = self._new_screen()
            screen.locale = locale
            screen.page = {"title": "Palier", "layout": "centered", "locale": locale}
            screen.runtime.work = work
            screen.element("error", {"body": reason})
            for archive in archives:
                screen.element("chat", archive)
        for ident in sorted(self._retired - screen.ids):
            screen.runtime.work.worker_bytes += self._emit({"op": "del", "id": ident}) or 0
        self._retired.clear()
        query = screen.urls.params()
        history = self._history_params
        # A user action may constrain a restored menu asynchronously.
        # A query started by Back itself must never replace Forward.
        if history is not None and self._edited_since_navigation and any(
            key in history and self._sent_query.get(key) == history[key] != value
            for key, value in query.items()
        ):
            self._history_params = history = None
        if history is not None and not sync_url:
            # Back/Forward can predate a field, including one mounted by a
            # later query. Publishing its default would truncate Forward.
            present = {k: v for k, v in query.items() if k in history}
            previous = {k: v for k, v in self._sent_query.items() if k in history}
            if present != previous and all(history[k] == v for k, v in present.items()):
                self._emit({"op": "query", "params": {**{k: [] for k in previous}, **present}})
            self._sent_query = self._query = present
        elif query != self._sent_query or (sync_url and screen.urls.fields):
            self._emit({"op": "query", "params": {**{k: [] for k in self._sent_query}, **query}})
            self._sent_query = query
            self._query = query
        if not self._restore and not self.pending:
            screen.recovery.discard_unmatched()
        if not self._restore and screen.recovery.warning:
            screen.recovery.warning = False
            message = ("Certains champs n’ont pas pu être restaurés. Vérifiez leurs valeurs."
                       if screen.french else "Some fields could not be restored. Check their values.")
            self._emit({"op": "toast", "body": message, "icon": "⚠"})
        for op in screen.changes():
            screen.runtime.work.worker_bytes += self._emit(op) or 0
        if self._inspect:
            accounting = vars(screen.runtime.work).copy()
            self._mounted = not self._previous_work
            self._last_work = {k: v - self._previous_work.get(k, 0) for k, v in accounting.items()}
            self._previous_work = accounting

    def checkpoint(self) -> Props:
        """Never persist commands, unsubmitted forms, table events or uploads."""
        if self._restore:  # an intermediate source error must not erase the last good state
            return self._restore.copy()
        return self.screen.recovery.save() if self.screen else {}

    def reload(self, program: Program) -> None:
        self._history_params = None
        if self.screen is not None:
            self._restore = self.checkpoint()
            self._retired.update(self.screen.ids)
            self._retired.update(self.screen._removed)
            try:
                self.close()
            except Exception as close_exc:  # noqa: BLE001 - still load repaired program; report old cleanup error
                report(close_exc)
        self.program = program
        self.run()

    def cancel(self) -> None:
        self._cancel.set()
        if self._headless and self.screen and get_ident() == self.screen.runtime._thread:
            self.pause()

    def close(self) -> None:
        screen, self.screen = self.screen, None
        archives, self._archives = self._archives, []
        with finish_all() as step:
            if screen is not None:
                step(screen.close)
            for ident in archives:
                step(self._emit, {"op": "chat", "params": {"op": "chat_clear", "conversation": ident}})

    @property
    def graph_size(self) -> int:
        return self.screen.runtime.counts()[2] if self.screen is not None else 0

    def stats(self) -> Props:
        ran, visited, total = self.screen.runtime.counts() if self.screen else (0, 0, 0)
        stats: Props = {"ran": ran, "visited": visited, "total": total}
        if self._inspect and self.screen is not None:
            execution: Props = {
                **self.screen.runtime.inspect(),
                "last_work": self._last_work.copy(),
                "mounted": self._mounted,
            }
            hints = _collect_inspect_hints(self.screen.runtime, execution["nodes"])
            if hints:
                execution["hints"] = hints
            stats["execution"] = execution
            usage = self.screen.jobs.bigquery.snapshot()
            if usage["jobs"]:
                stats["execution"]["bigquery"] = usage
        return stats


def _collect_inspect_hints(runtime: Any, nodes: list[Props]) -> list[Props]:
    """Emit structured, zero-value analyst hints from active SQL queries."""
    from .query import Query

    hints: list[Props] = []
    agg_groups: dict[tuple[str, str], list[int]] = {}
    for node in runtime._nodes.values():
        if isinstance(node, Query) and node._driver and node._last_sql_kind == "aggregate" and node._last_base_sql:
            agg_groups.setdefault((node._driver, node._last_base_sql), []).append(node.id)
    for (driver, _base_sql), ids in agg_groups.items():
        if len(ids) >= 2:
            hints.append(
                {
                    "code": "duplicate_warehouse_filter",
                    "driver": driver,
                    "count": len(ids),
                    "nodes": sorted(ids),
                }
            )
    for entry in nodes:
        reason = entry.get("fallback_reason")
        if reason:
            hints.append(
                {
                    "code": "duckdb_parquet_fallback",
                    "node": entry["id"],
                    "reason": reason,
                }
            )
    return hints
