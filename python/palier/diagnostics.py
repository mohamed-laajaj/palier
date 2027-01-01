"""A failure has two audiences. Visitors read fixed text and a reference; its cause stays on the operator's side."""

from __future__ import annotations

import math
import os
import sys
import threading
import traceback
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from time import monotonic
from types import FrameType
from typing import ClassVar

from .knobs import env_bool

Observer = Callable[[BaseException, str], None]
_observer: ContextVar[Observer | None] = ContextVar("palier_failure_observer", default=None)
_claims = threading.Lock()
_PALIER = os.path.dirname(os.path.abspath(__file__))
_STDLIB = os.path.dirname(os.path.abspath(os.__file__))
QUIET_SECONDS = 60.0  # the same place is written once in this period, then with the number of repeats
MAX_PLACES = 256


class Refusal(Exception):
    """Refused by Palier itself. The text belongs to the class, so no raised value can reach it."""

    public: ClassVar[str]

    def __init__(self, *_: object) -> None:
        super().__init__(self.public)


class ContainedError(RuntimeError):
    """What the readers of an asynchronous result can catch. The original is its __cause__."""


class Cancelled(ContainedError):
    """Work stopped on request. Its outcome can be unknown, but nothing went wrong."""


@dataclass
class Failure:
    """One occurrence, however many copies, elements and sessions read it."""

    line: str
    reference: str
    located: bool
    shown: str = ""
    claimed: bool = False
    detail: str = ""  # the full traceback, only with --inspect

    @property
    def record(self) -> dict[str, str]:
        return {"reference": self.reference, "line": self.line + (f", shown at {self.shown}" if self.shown else "")}


# ---- What a visitor reads ----------------------------------------------------


def with_reference(text: str, error: BaseException, *, french: bool = False) -> str:
    failure = trace(error)
    if failure is None:
        return text
    return f"{text} {'Référence :' if french else 'Reference:'} {failure.reference}"


def public_message(error: BaseException, *, french: bool = False) -> str:
    """The only text about a failure that may enter a frame, a page or a report."""
    if isinstance(error, Refusal):
        return type(error).public
    return with_reference(_neutral(french), error, french=french)


def _neutral(french: bool = False) -> str:
    return "Ce contenu n’a pas pu être chargé." if french else "This content could not be loaded."


# ---- Where it happened -------------------------------------------------------


def _printable(text: str, limit: int) -> str:
    return "".join(c if c.isprintable() else "?" for c in text[-limit:])


@lru_cache(maxsize=1024)
def _source(filename: str) -> tuple[str, bool]:
    """Return the name relative to an import root, never the private folder above it, and if it is the app's."""
    roots = [root for path in sys.path if filename.startswith((root := os.path.abspath(path)) + os.sep)]
    name = filename[len(max(roots, key=len)) + 1:] if roots else os.path.basename(filename)
    ours = os.path.isabs(filename) and not filename.startswith((_PALIER + os.sep, _STDLIB + os.sep))
    return _printable(name, 160), ours and not {"site-packages", "dist-packages"}.intersection(filename.split(os.sep))


def _place(error: BaseException) -> tuple[str, bool]:
    if isinstance(error, SyntaxError) and error.filename and os.path.isabs(error.filename):
        return f" at {_source(error.filename)[0]}:{error.lineno}", True
    # A wrapper built by hand has no frames of its own.
    seen: set[int] = set()
    while error.__traceback__ is None and error.__cause__ is not None and id(error) not in seen:
        seen.add(id(error))
        error = error.__cause__
    frames = [(*_source(frame.f_code.co_filename), line, frame.f_code.co_name)
              for frame, line in traceback.walk_tb(error.__traceback__)]
    if not frames:
        return "", False
    app = [frame for frame in frames if frame[1]]
    name, _, line, function = (app or frames)[-1]
    text = f" at {name}:{line} in {_printable(function, 80)}"
    if app and app[-1] is not frames[-1]:
        text += f" (raised at {frames[-1][0]}:{frames[-1][2]})"
    if len(app) > 1:  # A shared helper does not say which part of the app failed.
        name, _, line, function = app[0]
        text += f", called at {name}:{line} in {_printable(function, 80)}"
    return text, bool(app)


def _kind(error: BaseException) -> str:
    text = _printable(type(error).__name__, 80)
    if isinstance(error, BaseExceptionGroup):
        inner = sorted({_printable(type(e).__name__, 80) for e in error.exceptions})
        text += f"[{', '.join(inner[:3])}{', …' if len(inner) > 3 else ''}]"
    cause = error.__cause__
    seen: set[int] = set()
    while isinstance(cause, ContainedError) and id(cause) not in seen:
        seen.add(id(cause))
        cause = cause.__cause__
    return text if cause is None else f"{text} from {_printable(type(cause).__name__, 80)}"


def _terminal_inspect() -> bool:
    """True when --inspect is set or on a local loopback interactive developer terminal."""
    if env_bool("PALIER_INSPECT"):
        return True
    if os.environ.get("_PALIER_LOCAL_TERMINAL") == "1":
        try:
            return bool(sys.stderr is not None and sys.stderr.isatty())
        except (OSError, ValueError):
            return False
    return False


def _detail(error: BaseException) -> str:
    """The developer's terminal. Messages stay off piped logs and browsers unless --inspect is set."""
    try:
        if not _terminal_inspect():
            return ""
        # Ordinary Python adapters may translate a failed formula several
        # times. Follow only visible causes, stopping at the first stand-in:
        # its rendered detail already contains everything below that point.
        rendered = traceback.TracebackException.from_exception(error)
        current, frame = error, rendered
        seen = {id(error)}
        while True:
            prior, link = current.__cause__, frame.__cause__
            if prior is None and not current.__suppress_context__:
                prior, link = current.__context__, frame.__context__
            if prior is None or link is None or id(prior) in seen:
                break
            saved = prior.__dict__.get("_palier_forwarded")
            if isinstance(saved, Failure) and saved.detail:
                # Cut only this link in the detached snapshot. chain=False
                # would also hide the causes of unrelated group members.
                frame.__cause__ = frame.__context__ = None
                return saved.detail + "\nWhile reading that result:\n\n" + "".join(rendered.format())
            seen.add(id(prior))
            current, frame = prior, link
        return "".join(rendered.format())
    except Exception:  # noqa: BLE001 - a diagnostic must not replace the failure that it describes
        return ""


def trace(error: BaseException) -> Failure | None:
    """Identify a failure. Call it before its frames are dropped; None if nothing went wrong in the app."""
    if isinstance(error, (Refusal, Cancelled)):
        return None
    forwarded = error.__dict__.get("_palier_forwarded")
    if isinstance(forwarded, Failure):
        return forwarded
    if isinstance(error, ContainedError) and error.__cause__ is not None:
        error = error.__cause__
    failure = error.__dict__.get("_palier_failure")
    # A new raise of the same object attaches a fresh traceback. Readers
    # raising a stand-in, on the other hand, all share the original incident.
    if not isinstance(failure, Failure) or error.__traceback__ is not None:
        place, located = _place(error)
        line = _kind(error) + place
        # The place names the failure: it keeps its reference across sessions, workers and restarts.
        failure = Failure(line, "E-" + sha256(line.encode()).hexdigest()[:8].upper(), located, detail=_detail(error))
        _set(error, "_palier_failure", failure)
        BaseException.with_traceback(error, None)
    return failure


def _set(error: BaseException, name: str, value: object) -> None:
    # An application's exception can be a frozen dataclass, or guard its own attributes.
    BaseException.__setattr__(error, name, value)


def follow(error: BaseException, failure: Failure | None, cause: BaseException | None) -> BaseException:
    """Let a stand-in carry the reason and the reference of the failure it repeats."""
    if cause is not None:
        _set(error, "__cause__", cause)
    if failure is not None:
        _set(error, "_palier_forwarded", failure)
    return error


def freeze_failure(error: BaseException) -> Failure | None:
    """Capture diagnostics first, then detach the frames of the entire chain."""
    failure = trace(error)
    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        BaseException.with_traceback(item, None)
        pending += [item.__cause__, item.__context__]
        if isinstance(item, BaseExceptionGroup):
            pending += item.exceptions
    return failure


def without_frames(error: BaseException) -> BaseException:
    """Keep the cause, not the locals of a finished call or another session."""
    freeze_failure(error)
    return error


def contain(error: BaseException) -> Exception:
    """Hand a failure over to other threads and sessions without its text or its frames."""
    without_frames(error)
    if isinstance(error, (Refusal, ContainedError)):
        return error
    contained = ContainedError(_neutral())
    contained.__cause__ = error
    # The same exception may be raised again before this result is read.
    # Its cause remains available, but this delivery owns its occurrence.
    _set(contained, "_palier_forwarded", trace(error))
    return contained


def original(error: BaseException) -> BaseException:
    """Unwrap for private inspection only, never for incident accounting."""
    if isinstance(error, ContainedError) and error.__cause__ is not None:
        return error.__cause__
    return error


# ---- What the operator reads -------------------------------------------------


@contextmanager
def observing(observer: Observer | None) -> Iterator[None]:
    """Receive (cause, element id) in this thread. For the operator's process, never for a screen."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


def declared() -> str:
    """Where the app is declaring something. A failed SQL read has no other link with its source."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        name, ours = _source(frame.f_code.co_filename)
        if ours:
            return f"{name}:{frame.f_lineno}"
        frame = frame.f_back
    return ""


def report(error: BaseException, element: str = "", *, shown: str = "") -> None:
    """Call wherever a failure replaces something a visitor was about to see."""
    failure = trace(error)
    if failure is not None and not failure.located and not failure.shown:
        failure.shown = shown
    if observer := _observer.get():
        observer(error, element)


def claim(error: BaseException) -> Failure | None:
    """Return a failure to its first observer only. Three elements can show the same one."""
    failure = trace(error)
    with _claims:
        if failure is None or failure.claimed:
            return None
        failure.claimed = True
    return failure


class Journal:
    """The service journal of one process. Types and positions only, and no flood when a failure repeats."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._places: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def record(self, reference: str, line: str) -> None:
        now = monotonic()
        with self._lock:
            written, repeats = self._places.pop(reference, (-math.inf, 0))
            quiet = now - written < QUIET_SECONDS
            self._places[reference] = (written, repeats + 1) if quiet else (now, 0)
            if len(self._places) > MAX_PLACES:
                self._places.popitem(last=False)
        if quiet:
            return
        more = f" ({repeats} more since the last line)" if repeats else ""
        try:
            print(f"palier: {reference} {line}{more}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # deliberate: a closed journal must not stop a session
