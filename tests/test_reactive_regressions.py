"""Cross-cutting regressions between dynamic ownership, domains and shared reads."""

import sys
from types import SimpleNamespace

import pytest
from palier.ui.session import ReactiveSession


def value(ops, key):
    return next(
        op["props"]["value"] for op in reversed(ops) if op.get("id") == "k:" + key and op["op"] == "set"
    )


def test_view_rejects_its_own_guard_but_not_its_own_leaf(mount, error_detail):
    app, ops = mount("""
        import palier as p
        @p.view
        def panel():
            show = p.toggle("Détail",key="bad")
            if show(): p.text("Détail visible")
        @p.view
        def sibling():
            show = p.toggle("OK",key="ok")
            p.text(show)
    """)
    errors = [error_detail(op) for op in ops if op.get("kind") == "error"]
    assert len(errors) == 1 and "ReactiveError" in errors[0] and "@view" in errors[0]
    assert set(app.screen.controls) == {"k:ok"}
    app.update(app.prepare({"k:ok": True}))
    assert any(op.get("kind") == "text" and op["props"]["body"] == "True" for op in ops)


def test_live_bind_converges_before_downstream_observers_and_releases_when_empty(mount):
    app, ops = mount("""
        import palier as p
        domain=p.slider("Scope",0,2,key="i")
        chosen=p.state("Sud")
        fixed=p.select("All",["Nord","Sud","Est"],bind=chosen,key="fixed")
        selected=p.select("Available",lambda:[["Est","Nord"],["Nord"],[]][domain()],bind=chosen,key="live")
        p.text(p.derived(lambda: (domain(),chosen(),selected())))
    """)
    assert value(ops, "live") == value(ops, "fixed") == "Est"
    ops.clear()
    app.update(app.prepare({"k:i": 1}))
    assert value(ops, "live") == value(ops, "fixed") == "Nord"
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["(1, 'Nord', 'Nord')"]
    with pytest.raises(ValueError):
        app.prepare({"k:fixed": "Sud"})
    app.update(app.prepare({"k:i": 2}))
    app.update(app.prepare({"k:fixed": "Sud"}))
    assert value(ops, "fixed") == "Sud" and value(ops, "live") is None
    with pytest.raises(ValueError):
        app.prepare({"k:live": "Sud"})
    app.update(app.prepare({"k:i": 0}))
    assert value(ops, "live") == value(ops, "fixed") == "Est"


def test_pending_live_binding_does_not_lock_a_sibling(mount):
    app, ops = mount("""
        import palier as p
        chosen=p.state("a")
        @p.query
        async def values(): return ["c"]
        p.select("Options",values,bind=chosen,key="live")
        p.select("Other",["a","b","c"],bind=chosen,key="fixed")
        p.text(chosen)
    """)
    app.update(app.prepare({"k:fixed": "b"}))
    assert value(ops, "fixed") == "b"
    app.settle()
    assert value(ops, "fixed") == value(ops, "live") == "c"


def test_shared_client_in_two_helper_closures_and_a_distinct_client(mount, monkeypatch):
    namespace = SimpleNamespace(client=SimpleNamespace(name="one"))
    monkeypatch.setitem(sys.modules, "_remote", namespace)
    with pytest.warns(RuntimeWarning, match="same instance"):
        first, _ = mount("""
        import palier as p, _remote as r
        def panel(client):
            @p.query(scope="global",ttl=60)
            async def read(): return client.name
            p.text(read)
        panel(r.client)
    """)
    first.settle()
    for name in ("one", "two"):
        if name == "two":
            namespace.client = SimpleNamespace(name=name)
        out = []
        other = ReactiveSession(first.program, out.append)
        try:
            with pytest.warns(RuntimeWarning, match="same instance"):
                other.run()
            other.settle()
            assert out[-1]["props"]["body"] == name
            assert other.screen.runtime.work.query_hits == int(name == "one")
        finally:
            other.close()


def test_warehouse_duration_types_are_field_specific(tmp_path, monkeypatch):
    from palier.config import load_project

    conf = tmp_path / "palier.toml"
    header = '[warehouses.d]\ntable="sales"\ndriver="duckdb"\n'
    for name in ("ttl", "swr", "stale_while_revalidate"):
        conf.write_text(header + name + " = 5.5")
        config = load_project(str(tmp_path / "app.py"))
        assert dict(config.warehouses[0][1])[name] == 5.5
    for invalid in ("max_rows = 5.5", "ttl = true", "ttl = inf", "ttl = -1.5"):
        conf.write_text(header + invalid)
        with pytest.raises(ValueError):
            load_project(str(tmp_path / "app.py"))


def test_distinct_uses_materialized_rows_and_disambiguates_null(mount, tmp_path):
    pl = pytest.importorskip("polars")
    pl.DataFrame({"region": [None, "None", "NULL", None]}).write_parquet(tmp_path / "cities.parquet")
    app, ops = mount("""
        import palier as p
        base=p.data("cities.parquet")
        p.table(base)
        r=p.select("Region",base.distinct("region"),key="region")
        p.metric("Rows",base.where(region=r).count())
    """)
    assert not any(op.get("kind") == "error" for op in ops), ops
    assert app.screen.runtime.work.scans == 1
    labels = next(o["props"]["options"] for o in ops if o.get("kind") == "selectbox")
    assert labels[:2] == ["NULL", "None"] and len(set(labels)) == 3
    for choice, rows in [("None", "1"), (labels[-1], "2")]:
        app.update(app.prepare({"k:region": choice}))
        assert next(o["props"]["value"] for o in reversed(ops) if o.get("kind") == "metric") == rows
    assert app.screen.runtime.work.scans == 1


def test_select_from_already_requested_table_needs_one_parquet_scan(mount, tmp_path):
    pl = pytest.importorskip("polars")
    pl.DataFrame({"region": ["A", "B"]}).write_parquet(tmp_path / "cities.parquet")
    app, ops = mount("""
        import palier as p
        @p.view
        def panel():
            d=p.data("cities.parquet")
            p.table(d)
            p.select("Region",d.distinct("region"))
    """)
    assert [op.get("kind") for op in ops if op["op"] == "set"] == ["dataframe", "selectbox"]
    assert app.screen.runtime.work.scans == 1


def test_lazy_tab_remount_preserves_the_lineage_of_a_cached_frame(mount, monkeypatch):
    pytest.importorskip("polars")
    monkeypatch.setenv("PALIER_TABLE_SLICES", "1")
    app, ops = mount(
        """
        import polars as pl, palier as p
        d=p.data(pl.DataFrame({"x":["a","b","c"],"v":[1,2,3]}))
        c=p.bar(d,x="x",y="v",select="x",key="chart")
        view=d.where(x=c.selection)
        p.tabs({"Table":lambda:p.table(view,key="rows"),"Other":lambda:p.text("other")},lazy=True,key="tabs")
    """,
        inspect=True,
    )
    version = next(op["props"]["data_version"] for op in ops if op.get("kind") == "chart")
    for pos in (1, 0):
        app.update(app.prepare({"k:tabs": pos}))
    app.update(app.prepare({"k:chart": {"data_version": version, "selection": {"rows": [1]}}}))
    work = app.stats()["execution"]["last_work"]
    assert (work["table_slices"], work["table_bytes"]) == (1, 0)


def test_explicit_query_cache_key_shares_equivalent_clients_but_not_principals(mount):
    from palier.user import UserContext

    alice = UserContext(True, "alice")
    first, _ = mount(
        """
        import palier as p
        from types import SimpleNamespace
        def factory(client):
            @p.query(scope="user",ttl=60,cache_key="catalog:v1")
            async def read(ctx): return ctx.user.id+client.name
            p.text(read)
        factory(SimpleNamespace(name="catalog"))
    """,
        user=alice,
    )
    first.settle()
    for principal in (alice, UserContext(True, "bob")):
        out = []
        other = ReactiveSession(first.program, out.append, user=principal)
        try:
            other.run()
            other.settle()
            assert out[-1]["props"]["body"] == principal.id + "catalog"
            assert other.screen.runtime.work.query_hits == int(principal == alice)
        finally:
            other.close()


def test_bound_multiple_reconciles_direct_state_and_uses_a_single_query(mount, monkeypatch):
    spy = SimpleNamespace(calls=[])
    monkeypatch.setitem(sys.modules, "_calls", spy)
    app, ops = mount("""
        import palier as p, _calls
        first=p.toggle("Change",key="a")
        chosen=p.state(p.Selection(("B","C")))
        p.select("Live",lambda:["C"] if first() else ["B","C"],multiple=True,bind=chosen,key="b")
        @p.query(inputs={"first":first,"chosen":chosen})
        async def data(first,chosen):
            _calls.calls.append((first,chosen.keys))
            return len(chosen.keys)
        p.text(data)
    """)
    app.settle()
    app.update(app.prepare({"k:a": True}))
    app.settle()
    assert value(ops, "b") == ["C"]
    assert spy.calls == [(False, ("B", "C")), (True, ("C",))]


def test_two_live_menus_reconcile_their_intersection_in_one_tick(mount):
    app, ops = mount("""
        import palier as p
        a = p.toggle("Limit",key="limit")
        chosen = p.state(p.Selection(("A","B","C")))
        p.select("First",lambda:["A","B"] if a() else ["A","B","C"],bind=chosen,multiple=True,key="first")
        p.select("Second",lambda:["B","C"] if a() else ["A","B","C"],bind=chosen,multiple=True,key="second")
        p.text(p.derived(lambda: (a(),chosen().keys)))
    """)
    ops.clear()
    app.update(app.prepare({"k:limit": True}))
    assert not [op for op in ops if op.get("kind") == "error"]
    assert value(ops, "first") == value(ops, "second") == ["B"]
    assert [op["props"]["body"] for op in ops if op.get("kind") == "text"] == ["(True, ('B',))"]


def test_warehouse_menu_keeps_sql_null_distinct_from_literal_none(mount, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "sales.db"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE sales(region VARCHAR)")
        db.execute("INSERT INTO sales VALUES (NULL), ('None'), ('NULL'), (NULL)")
    app, ops = mount(f"""
        import palier as p
        d=p.data(p.sql.duckdb("sales",database={str(path)!r}))
        r=p.select("Region",d.distinct("region"),key="region")
        p.metric("Rows",d.where(region=r).count())
    """)
    app.settle()
    assert not [op for op in ops if op.get("kind") == "error"]
    labels = next(o["props"]["options"] for o in reversed(ops) if o.get("kind") == "selectbox")
    assert set(labels[:2]) == {"None", "NULL"} and len(set(labels)) == 3
    for label, expected in [(labels[-1], "2"), ("None", "1")]:
        app.update(app.prepare({"k:region": label}))
        app.settle()
        assert next(o["props"]["value"] for o in reversed(ops) if o.get("kind") == "metric") == expected
