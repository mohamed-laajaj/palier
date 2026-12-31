"""Classes declared in the app script live in one mount. The process's __main__ is never theirs."""

import dataclasses
import gc
import hashlib
import pickle
import re
import sys
import textwrap
import time
from datetime import date
from pathlib import Path
from types import FunctionType, SimpleNamespace

import pytest
from palier.ui._modules import input_key
from palier.ui.session import Program, ReactiveSession

PAGES = [Path(__file__).resolve().parents[1] / page for page in ("docs/MODULES.md", "docs/fr/MODULES.md")]

APP = """
    from __future__ import annotations
    import dataclasses, enum, weakref
    import palier as p, _seen

    class Period(enum.Enum):
        MONTH = "month"
        YEAR = "year"

    @dataclasses.dataclass(frozen=True)
    class Report:
        period: Period

    _seen.classes += [weakref.ref(Period), weakref.ref(Report)]
    choice = p.select("Period", ["MONTH", "YEAR"], key="pick")

    @p.query(inputs=lambda: {"report": Report(Period[choice()])}, ttl="30s", scope="SCOPE")
    def load(report):
        _seen.calls.append("TAG")
        return f"TAG {report.period.value}"

    p.text(load)
    if __name__ == "__main__":
        p.text("guard")
"""


def app(tag, scope="session"):
    return APP.replace("TAG", tag).replace("SCOPE", scope)


def texts(ops):
    """What the visitor reads now, in mount order."""
    leaves = {op["id"]: op["props"]["body"] for op in ops if op.get("kind") in ("text", "error")}
    return [leaves[ident] for ident in sorted(leaves, key=lambda ident: int(ident.partition(":")[2]))]


@pytest.fixture
def seen(monkeypatch):
    probe = SimpleNamespace(classes=[], calls=[])
    monkeypatch.setitem(sys.modules, "_seen", probe)
    return probe


@pytest.fixture
def twin():
    """Another session of an already mounted program."""
    sessions = []

    def start(program):
        ops = []
        sessions.append(ReactiveSession(program, ops.append))
        sessions[-1].run()
        sessions[-1].settle()
        return sessions[-1], ops

    yield start
    for session in sessions:
        session.close()


def test_script_classes_key_a_cached_query_in_their_own_session(mount, twin, seen):
    main = sys.modules["__main__"]
    one, one_ops = mount(app("one"))
    two, two_ops = mount(app("two"))  # another program that declares the same names
    one.settle()
    two.settle()
    _, twin_ops = twin(one.program)
    shown = [texts(ops) for ops in (one_ops, two_ops, twin_ops)]
    assert shown == [["one month", "guard"], ["two month", "guard"], ["one month", "guard"]]
    assert sorted(seen.calls) == ["one", "one", "two"]

    for pick in ("YEAR", "MONTH"):
        one.update(one.prepare({"k:pick": pick}))
        one.settle()
    assert texts(one_ops) == ["one month", "guard"]
    assert sorted(seen.calls) == ["one", "one", "one", "two"]  # YEAR was computed, MONTH was reused
    assert one.screen.runtime.work.query_hits == 1
    assert sys.modules["__main__"] is main and not hasattr(main, "Period")


def _wait_collected(refs, timeout: float = 2.0):
    """Wait briefly for async worker threads to unwind after close(), without masking real leaks."""
    deadline = time.monotonic() + timeout
    while True:
        gc.collect()
        alive = [ref() for ref in refs]
        if all(item is None for item in alive) or time.monotonic() >= deadline:
            return alive
        time.sleep(0.01)


def test_a_shared_scope_never_merges_the_classes_of_two_sessions(mount, twin, seen):
    warned = "load: a shared query input uses Period, Report, declared in the app script"
    with pytest.warns(RuntimeWarning, match=warned):
        first, ops = mount(app("own", scope="global"))
    first.settle()
    with pytest.warns(RuntimeWarning, match=warned):
        other, other_ops = twin(first.program)
    assert texts(ops) == texts(other_ops) == ["own month", "guard"]
    assert seen.calls == ["own", "own"] and other.screen.runtime.work.query_hits == 0

    first.close()
    other.close()
    assert _wait_collected(seen.classes) == [None] * 4  # a key of the shared cache keeps no session alive


def test_reload_then_close_release_the_classes_of_each_mount(mount, seen, tmp_path):
    session, ops = mount(app("old"))
    session.settle()
    (tmp_path / "app.py").write_text(textwrap.dedent(app("new")), encoding="utf-8")
    session.reload(Program.load(tmp_path / "app.py"))
    session.settle()
    assert texts(ops) == ["new month", "guard"] and seen.calls == ["old", "new"]
    assert _wait_collected(seen.classes[:2]) == [None, None]
    assert [ref() is None for ref in seen.classes[2:]] == [False, False]

    session.close()
    assert _wait_collected(seen.classes) == [None] * 4 and not session.program.broker.entries


def test_postponed_annotations_and_pickle_resolve_only_the_current_mount(mount, twin, seen):
    main = sys.modules["__main__"]
    first, ops = mount("""
        from __future__ import annotations
        from dataclasses import dataclass, InitVar, KW_ONLY, fields
        from typing import ClassVar, get_type_hints
        import pickle, _seen, palier as p

        @dataclass
        class Record:
            limit: ClassVar[int] = 2
            seed: InitVar[int]
            _: KW_ONLY
            parent: Record | None = None

        if __name__ == "__main__":
            assert [f.name for f in fields(Record)] == ["parent"]
            assert get_type_hints(Record)["parent"] == Record | None
            assert type(pickle.loads(pickle.dumps(Record(1)))) is Record
            _seen.calls.append(Record.__module__)
            p.text("ok")
    """)
    second, other = twin(first.program)
    assert texts(ops) == texts(other) == ["ok"]
    one, two = seen.calls
    assert one != two and sys.modules["__main__"] is main
    first.close()
    assert one not in sys.modules and two in sys.modules
    second.close()
    assert two not in sys.modules


def test_failed_mount_does_not_leave_an_app_module(mount, seen):
    mount("import _seen\n_seen.calls.append(globals()['__name__'])\nraise ValueError('broken')")
    assert seen.calls[0] not in sys.modules


def test_input_key_tells_homonymous_declarations_apart_and_keeps_importable_inputs():
    def declare():
        cls = type("Period", (), {"__module__": "__main__", "__eq__": lambda self, other: True, "__hash__": None})
        return cls, FunctionType((lambda: None).__code__, {"__name__": "__main__"}, "pick")

    (one, pick), (two, other) = declare(), declare()
    assert input_key({"x": one}) == input_key({"x": one}) != input_key({"x": two})
    assert input_key({"x": one()}) == input_key({"x": one()}) != input_key({"x": two()})
    assert input_key({"x": pick}) == input_key({"x": pick}) != input_key({"x": other})

    values = {"n": 1, "day": date(2026, 1, 2), "kind": SimpleNamespace, "items": [SimpleNamespace(a=(1.5, None))]}
    assert input_key(values) == (hashlib.sha256(pickle.dumps(sorted(values.items()), protocol=5)).digest(),)


@pytest.mark.parametrize("page", PAGES, ids=("en", "fr"))
def test_documented_module_is_shared_by_two_sessions(page, tmp_path, monkeypatch, twin):
    text = page.read_text(encoding="utf-8")
    files = dict(re.findall(r'^```python title="(\w+\.py)"\n(.*?)^```', text, re.MULTILINE | re.DOTALL))
    assert set(files) == {"models.py", "app.py"}
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "models", raising=False)
    try:
        first, ops = twin(Program.load(tmp_path / "app.py"))
        other, other_ops = twin(first.program)
        rows = "month : 3 lignes" if page.parent.name == "fr" else "month: 3 rows"
        assert texts(ops) == texts(other_ops) == [rows]
        assert (first.screen.runtime.work.query_hits, other.screen.runtime.work.query_hits) == (0, 1)
        models = sys.modules["models"]
        assert [field.name for field in dataclasses.fields(models.Report)] == ["period"]
        assert pickle.dumps(models.Period.YEAR)  # by reference to the module: no PicklingError
    finally:
        sys.modules.pop("models", None)
