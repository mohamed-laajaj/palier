"""Contract between a mounted program, the worker and the existing view protocol."""

import io
import queue
import textwrap
from importlib.util import find_spec

import palier.cli
import palier.worker
import pyarrow as pa
import pytest
from palier.config import load_project
from palier.ui.session import Program


def program(path, source):
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return Program.load(path)


def test_static_tree_dynamic_dependencies_and_early_cutoff(mount):
    app, ops = mount(
        """
        import palier as p
        p.page(title="Résumé", layout="wide")
        with p.sidebar:
            switch = p.toggle("Afficher", key="show")
            units = p.slider("Quantité", 0, 10, 4, key="n")
        with p.grid(3):
            with p.card("Total", span=2):
                parity = p.derived(lambda: units() % 2)
                @p.derived
                def label():
                    return str(parity()) if switch() else "masqué"
                p.text(label)
            p.markdown("**Fixe**")
    """,
        inspect=True,
    )
    page, toggle, slider, grid, card, text, fixed = ops
    assert page["op"] == "page" and page["title"] == "Résumé"
    assert toggle["parent"] == slider["parent"] == "sidebar"
    assert card["parent"] == fixed["parent"] == grid["id"]
    assert text["parent"] == card["id"] and card["props"]["span"] == 2
    assert text["props"]["body"] == "masqué"

    ops.clear()
    app.update(app.prepare({"k:n": 5}))
    assert [op["id"] for op in ops] == [slider["id"]]
    assert app.stats()["execution"]["last"]["evaluated"] == []
    app.update(app.prepare({"k:show": True}))
    assert ops[-1]["id"] == text["id"] and ops[-1]["props"]["body"] == "1"
    ops.clear()
    app.update(app.prepare({"k:n": 7}))
    assert [op["id"] for op in ops] == [slider["id"]]
    assert app.stats()["execution"]["last"]["skipped"] == [text["props"]["_inspect_node"]]
    ops.clear()
    app.update(app.prepare({"k:n": 7}))
    assert not ops and app.stats()["visited"] == 0


def test_typed_inputs_bindings_and_one_publication_per_batch(mount):
    app, ops = mount(
        """
        import palier as p
        qty = p.state(2)
        p.slider("N", 0, 10, step=2, bind=qty, key="n")
        p.number("N bis", bind=qty, key="also")
        price = p.select("Prix", [10, 20], key="price")
        p.toggle("Option", key="flag")
        p.input("Nom", key="name", max_chars=3)
        p.input("Lecture", disabled=True, key="disabled")
        p.metric("Montant", p.derived(lambda: price() * qty()), delta=qty, format="EUR")
    """,
        inspect=True,
    )
    assert ops[-1]["props"]["value"] == "20.00 €"
    ops.clear()
    bad = (
        {},
        {"k:flag": 1},
        {"k:n": True},
        {"k:n": 3},
        {"k:price": 20},
        {"k:price": "30"},
        {"k:also": 12},
        {"k:also": 0.1},
        {"k:also": float("inf")},
        {"k:also": 10**80},
        {"k:name": "trop"},
        {"k:disabled": "x"},
        {"unknown": False},
        {"k:n": 4, "k:also": 6},
        {"k:n": 4, "k:price": []},
    )
    for batch in bad:
        with pytest.raises(ValueError):
            app.prepare(batch)
    assert not ops and app.stats()["execution"]["revision"] == 0

    app.update(app.prepare({"k:n": 4, "k:price": "20"}))
    assert {op["id"] for op in ops if op["widget"]} == {"k:n", "k:also", "k:price"}
    (metric,) = [op["props"] for op in ops if op["kind"] == "metric"]
    assert metric["value"] == "80.00 €" and metric["delta"] == "4"
    assert len(metric["_inspect_node"]) == 2
    assert len(app.stats()["execution"]["last"]["evaluated"]) == 1


def test_failed_formula_recovers_in_place_without_losing_sibling_updates(mount, error_detail):
    app, ops = mount("""
        import palier as p
        n = p.number("N", 2, key="n")
        quotient = p.derived(lambda: 12 // n())
        p.metric("A", quotient)
        p.metric("B", quotient)
        p.text(p.derived(lambda: n() + 1))
    """)
    leaves = [op["id"] for op in ops if op.get("kind") == "metric"]
    ops.clear()
    app.update(app.prepare({"k:n": 0}))
    assert [op["id"] for op in ops if op["kind"] == "error"] == leaves
    assert "ZeroDivisionError" in error_detail(ops[1])
    assert ops[-1]["props"]["body"] == "1"
    ops.clear()
    app.update(app.prepare({"k:n": 4}))
    assert [(op["id"], op["props"]["value"]) for op in ops if op["kind"] == "metric"] == [
        (key, "3") for key in leaves
    ]


@pytest.mark.parametrize(
    "broken",
    [
        "p.title(",
        'p.text("partial"); raise RuntimeError("no")',
        'p.input("A", key="a"); p.input("B", key="a")',
    ],
)
def test_reload_disposes_old_graph_removes_old_leaves_and_repairs_bad_mount(mount, broken):
    app, ops = mount("""
        import palier as p
        name = p.input("Nom", key="nom")
        p.text(name)
    """)
    before = app.screen.runtime
    assert before.inspect()["subscriptions"] == 2
    path = app.program.path
    ops.clear()
    app.reload(program(path, "import palier as p\n" + broken))
    assert not before.inspect()["nodes"] and not before.inspect()["subscriptions"]
    assert {op["id"] for op in ops if op["op"] == "del"} == {"k:nom", "v:1"}
    assert [op["kind"] for op in ops if op["op"] == "set"] == ["error"]
    assert not app.screen.controls
    ops.clear()
    app.reload(program(path, 'import palier as p\np.title("Corrigé")'))
    assert ops[-1]["kind"] == "title" and ops[-1]["props"]["body"] == "Corrigé"


def test_named_parquet_lazy_view_shared_by_chart_metrics_and_arrow_table(tmp_path, mount):
    pl = pytest.importorskip("polars")
    (tmp_path / "palier.toml").write_text('[sources]\nsales="sales.parquet"\n')
    pl.DataFrame({"team": [1, 2, 1, 2], "name": ["x", "y", "x", "z"], "amount": [4, 6, 8, 9]}).write_parquet(
        tmp_path / "sales.parquet"
    )
    app, ops = mount(
        """
        import palier as p
        base = p.data("sales")
        team = p.select("Équipe", base.distinct("team"), key="t")
        view = base.where(team=team)
        p.metric("Somme", view.sum("amount"))
        p.metric("Compte", view.count())
        p.bar(view, x="name", y="amount")
        p.table(view)
        p.table(view)
        p.metric("Aucun droit", base.where(team=[]).count())
        p.input("Note", key="note")
    """,
        inspect=True,
    )
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["12", "2", "0"]
    assert len([op for op in ops if op["op"] == "table"]) == 1
    assert app.stats()["execution"]["work"]["scans"] == 3  # domain, filtered view, empty view
    ops.clear()
    app.update(app.prepare({"k:note": "a"}))
    assert app.stats()["execution"]["work"]["scans"] == 3
    assert [op["id"] for op in ops] == ["k:note"]
    ops.clear()
    app.update(app.prepare({"k:t": "2"}))
    assert app.stats()["execution"]["work"]["scans"] == 4
    (table,) = [op for op in ops if op["op"] == "table"]
    assert pa.ipc.open_stream(io.BytesIO(table["blob"])).read_all()["amount"].to_pylist() == [6, 9]
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["15"]


def test_python_formulas_and_in_memory_tables_do_not_depend_on_file_scans(mount):
    pytest.importorskip("pandas")
    pytest.importorskip("polars")
    app, ops = mount(
        """
        import pandas as pd
        import polars as pl
        import palier as p
        source = pd.DataFrame({"n": [2, 3]})
        k = p.number("k", 2, key="k")
        @p.derived
        def amounts():
            return source.assign(c=source["n"] * k())
        @p.derived
        def positives():
            frame = pl.from_pandas(amounts())
            return frame.select(pl.when(pl.col("c") > 0).then(pl.col("c")).otherwise(0).sum()).item()
        p.metric("Positifs", positives)
        p.table(amounts)
        p.metric("Statique", p.data(source).sum("n"))
    """,
        inspect=True,
    )
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["10", "5"]
    ops.clear()
    app.update(app.prepare({"k:k": -1}))
    assert [op["props"]["value"] for op in ops if op.get("kind") == "metric"] == ["0"]
    assert len(app.stats()["execution"]["last"]["evaluated"]) == 2
    assert app.stats()["execution"]["work"]["scans"] == 0
    (blob,) = [op["blob"] for op in ops if op["op"] == "table"]
    assert pa.ipc.open_stream(blob).read_all()["c"].to_pylist() == [-2, -3]


@pytest.mark.parametrize("followup", ["resume", "filter"])
def test_worker_bypasses_legacy_engine_even_on_reload_and_early_cancel(tmp_path, monkeypatch, followup):
    script = tmp_path / "app.py"
    script.write_text('import palier as p\nn=p.slider("N", key="n")\np.text(n)')
    monkeypatch.setenv("PALIER_INSPECT", "1")
    monkeypatch.setenv("PALIER_WORKER_CHECKPOINT", "1")

    for name in ("analysis", "effects", "engine", "api", "native", "edit", "v2"):
        assert find_spec(f"palier.{name}") is None
    messages = queue.Queue()

    class Pipe:
        cancel_next = False

        def send(self, message, blob=b""):
            if self.cancel_next and message.get("busy"):
                self.cancel_next = False
                service.handle({"type": "cancel", "sid": "one"})
            messages.put(message)
            return 10

    def idle():
        received = []
        while True:
            msg = messages.get(timeout=5)
            if msg.get("busy") is False:
                return received, msg
            if msg["op"] == "set":
                received.append(msg)

    pipe = Pipe()
    service = palier.worker.Worker(script, pipe)
    service.handle({"type": "invalidate", "sid": "*"})
    assert messages.empty()
    service.handle({"type": "open", "sid": "one"})
    runner = service.runners["one"]
    try:
        ui, first = idle()
        assert [e["kind"] for e in ui] == ["slider", "text"]
        assert first["execution"]["work"]["worker_bytes"] == 30
        stamp = {"id": "set-n", "base": 1, "generation": first["native"]["generation"]}
        values = {"k:n": 6, "__palier_event__": stamp}
        service.handle({"type": "events", "sid": "one", "values": dict(values)})
        assert idle()[1]["rejected"] == "protocol_version"
        stamp["v"] = 1
        pipe.cancel_next = True
        service.handle({"type": "events", "sid": "one", "values": dict(values)})
        ui, cancelled = idle()
        assert not ui and cancelled["cancelled"] and cancelled["native"]["revision"] == 1
        if followup == "resume":
            service.handle({"type": "resume", "sid": "one"})
        else:
            # Even with a valid stamp no action may cross an uncommitted pass.
            service.handle({"type": "events", "sid": "one", "values": {
                "__palier_event__": {**stamp, "id": "click"}, "k:action": True,
            }})
            assert idle()[1]["rejected"] == "stale_view"
            service.handle({"type": "events", "sid": "one", "values": {
                "__palier_event__": {**stamp, "id": "queued"}, "k:n": 9,
            }})
        ui, resumed = idle()
        assert ui[-1]["props"]["body"] == ("6" if followup == "resume" else "9")
        assert resumed["native"]["revision"] == 2
        script.write_text('import palier as p\np.title("Nouvelle version")')
        service._restart()
        ui, reloaded = idle()
        assert ui[0]["props"]["body"] == "Nouvelle version" and reloaded["native"]["revision"] == 3
    finally:
        service.handle({"type": "close", "sid": "one"})
        runner.join(5)
    assert not runner.is_alive() and runner.session.screen is None


def test_root_entry_point_needs_no_mode_or_config(tmp_path, monkeypatch, capsys):
    path = tmp_path / "app.py"
    path.write_text("import palier as p\np.text('ready')")
    assert load_project(path).root == str(tmp_path.resolve())
    assert Program.load(path).code is not None
    for args in (["run", "--edit"], ["run", "--speculate"], ["run", "--profile", "legacy"], ["check"]):
        with pytest.raises(SystemExit) as error:
            palier.cli.main([*args, str(path)])
        assert error.value.code == 2
    (tmp_path / "palier.toml").write_text('api="obsolete"')
    with pytest.raises(ValueError, match="remove 'api'"):
        load_project(path)
    new = tmp_path / "new.py"
    with pytest.raises(SystemExit) as error:
        palier.cli.main(["run", "--edit", str(new)])
    assert error.value.code != 0 and not new.exists()


def test_pending_at_mount_then_healthy_then_pending_again(mount):
    app, ops = mount("""
        import palier as p
        from palier.reactive import Deferred
        p.page(locale="en")
        p.select("a", [1,2], multiple=True)
        p.select("b", [1,2], multiple=True, empty="none")
        pending = Deferred()
        p.metric("Result", p.derived(lambda: pending() * 2), span=3)
    """)
    assert [op["props"]["placeholder"] for op in ops if op.get("kind") == "multiselect"] == ["All", "None"]
    assert ops[-1]["kind"] == "spinner" and ops[-1]["props"]["span"] == 3
    ident = ops[-1]["id"]
    pending = next(n for n in app.screen.runtime._nodes.values() if n.kind == "deferred")
    pending.start().resolve(12)
    app.run()
    assert ops[-1]["id"] == ident and ops[-1]["props"]["value"] == "24"
    pending.start()
    app.run()
    assert ops[-1]["id"] == ident and ops[-1]["kind"] == "spinner"
    assert app.prepare({"__palier_popstate__": {"x": ["unrelated"]}}) == {}


def test_project_reload_reparses_sources_and_survives_bad_toml(tmp_path, monkeypatch):
    source = tmp_path / "pilot.py"
    source.write_text("import palier as p")
    config = tmp_path / "palier.toml"
    pipe = type("Pipe", (), {"send": lambda *_: 0})()
    worker = palier.worker.Worker(source, pipe)
    assert worker._watched_snapshot()[config] == -1
    config.write_text('[sources]\nx="new.csv"')
    assert worker._watched_snapshot()[config] != -1
    worker._restart()
    assert dict(worker.program.project.sources) == {"x": "new.csv"}
    config.write_text("[broken")
    worker._restart()
    assert worker.program.error
    config.write_text('')
    worker._restart()
    assert worker.program.error is None and not worker.program.project.sources


def test_reload_excludes_packages_and_namespaces_in_arbitrary_virtualenvs(tmp_path, monkeypatch):
    import sys
    from types import ModuleType, SimpleNamespace

    from palier.worker import Worker, is_local_project_file

    env = tmp_path / "outils-python"
    site = env / "lib/python3.11/site-packages"
    (site / "numpy").mkdir(parents=True)
    (env / "pyvenv.cfg").touch()
    local = tmp_path / "local"
    local.mkdir()

    def package(name, paths, filename=None):
        module = ModuleType(name)
        module.__path__ = [str(p) for p in paths]
        if filename:
            filename.touch()
            module.__file__ = str(filename)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    installed = package("demo_numpy", [site / "numpy"], site / "numpy/__init__.py")
    namespace = package("shared_ns", [site, local])
    package("project_ns", [local])
    package("project_pkg", [local], local / "__init__.py")
    (env / "helper.py").touch()
    assert not is_local_project_file(env / "helper.py", tmp_path)
    assert not is_local_project_file(site / "numpy/__init__.py", tmp_path)
    Worker._evict_local_modules(SimpleNamespace(path=tmp_path / "app.py"))
    assert sys.modules["demo_numpy"] is installed and sys.modules["shared_ns"] is namespace
    assert "project_ns" not in sys.modules and "project_pkg" not in sys.modules
