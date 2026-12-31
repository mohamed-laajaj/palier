"""The local analytical contract, including what actually runs at the Polars boundary."""

import palier as p
import pyarrow as pa
import pytest
from palier.reactive import Runtime

pl = pytest.importorskip("polars")


def work(app):
    return app.stats()["execution"]["work"]


def leaf(ops, key):
    return next(op["props"] for op in reversed(ops) if op.get("id") == "k:" + key)


def event(props, *rows):
    return {"data_version": props["data_version"], "selection": {"rows": list(rows)}}


def metrics(ops):
    return {op["props"]["label"]: op["props"]["value"] for op in ops if op.get("kind") == "metric"}


def test_empty_selection_is_not_an_empty_permissions_list():
    rt = Runtime()
    with rt.mount():
        source = p.data(pa.table({"id": [1, 2, 3, 4], "team": [1, 2, 1, None]}))
        for predicate in (p.ALL, p.Selection()):
            assert source.where(team=predicate).count().peek() == 4
        for predicate in ([], set(), (), frozenset(), p.Selection(empty="none")):
            assert source.where(team=predicate).count().peek() == 0
        assert source.where(team=p.NULL).to_arrow()["id"].to_pylist() == [4]
        assert source.where(team=[2, p.NULL]).to_polars()["id"].to_list() == [2, 4]
        assert source.where(team=p.Selection((1,))).count().peek() == 2
        grouped = source.select("id", "team").group_by("team").agg(id="sum")
        assert grouped.sort("id", descending=True).limit(2).to_polars()["id"].to_list() == [4, 4]
        assert source.limit(0).to_arrow().num_rows == 0
        with pytest.raises(ValueError):
            source.limit(True)
    rt.close()


def test_multiple_control_uses_typed_keys_and_validates_the_whole_intent(mount):
    app, ops = mount(
        """
        import palier as p
        import polars as pl
        d = p.data(pl.DataFrame({"team": [1, 2, 3]}).lazy())
        pick = p.select("Filter", [1,2,3], multiple=True, key="teams")
        allow = p.select("Subgroup", [1,2,3], multiple=True, empty="none", key="allow")
        p.metric("Filter", d.where(team=pick).count())
        p.metric("Subgroup", d.where(team=allow).count())
    """,
        inspect=True,
    )
    assert metrics(ops) == {"Filter": "3", "Subgroup": "0"}
    for bad in (["2", "2"], "2", [2], ["unknown"], None):
        with pytest.raises(ValueError):
            app.prepare({"k:teams": ["1"], "k:allow": bad})
    assert app.stats()["execution"]["revision"] == 0
    ops.clear()
    app.update(app.prepare({"k:teams": ["1", "3"], "k:allow": ["2"]}))
    assert metrics(ops) == {"Filter": "2", "Subgroup": "1"}
    assert leaf(ops, "teams")["value"] == ["1", "3"]
    assert app.screen.controls["k:teams"].state.peek().keys == (1, 3)


def test_one_polars_projection_for_sibling_metrics_not_just_one_reported_scan(mount, tmp_path, monkeypatch):
    pl.DataFrame({"team": ["a", "a", "b"], "n": [2, 6, 9]}).write_parquet(tmp_path / "data.parquet")
    collect = pl.LazyFrame.collect
    schemas = []

    def spy(plan, *args, **kwargs):
        schemas.append(plan.collect_schema().names())
        return collect(plan, *args, **kwargs)

    monkeypatch.setattr(pl.LazyFrame, "collect", spy)
    app, ops = mount(
        """
        import palier as p
        team = p.select("Team", ["a","b"], key="team")
        d = p.data("data.parquet").where(team=team)
        p.metric("Rows", d.count())
        p.metric("Sum", d.sum("n"))
        p.metric("Mean", d.mean("n"))
        p.metric("Min", d.min("n"))
        p.metric("Max", d.max("n"))
        p.metric("Twice", p.derived(lambda: total() * 2))
        total = d.sum("n")
        p.toggle("Unrelated", key="extra")
    """,
        inspect=True,
    )
    assert metrics(ops) == {"Rows": "2", "Sum": "8", "Mean": "4.0", "Min": "2", "Max": "6", "Twice": "16"}
    assert len(schemas) == 1 and len(schemas[0]) == 5
    assert work(app)["scans"] == work(app)["aggregate_plans"] == 1
    app.update(app.prepare({"k:extra": True}))
    assert len(schemas) == 1
    app.update(app.prepare({"k:team": "b"}))
    assert len(schemas) == 2 and schemas[1] == schemas[0]
    assert metrics(ops)["Twice"] == "18"
    assert work(app)["scans"] == work(app)["aggregate_plans"] == 2
    assert work(app)["aggregates"] == 10


def test_linked_selection_is_atomic_and_never_broadens_a_missing_filter(mount, tmp_path):
    (tmp_path / "input.csv").write_text("month,area,n,id\n1,B,20,1\n1,A,7,2\n1,A,10,3\n2,A,200,4\n")
    app, ops = mount(
        """
        import palier as p
        month = p.select("Month", [1,2], key="month")
        base = p.data("input.csv").where(month=month)
        bars = p.bar(base, x="area", y="n", order="value", select="area", key="areas")
        view = base.where(area=bars.selection)
        p.metric("Total", view.sum("n"))
        p.metric("Count", view.count())
        p.line(view, x="id", y="n", key="detail")
        t = p.table(view, row_key="id", key="rows")
        p.download("XLSX", data=t.filtered)
        p.download("CSV", data=t.filtered, format="csv")
    """,
        inspect=True,
    )
    bars = leaf(ops, "areas")
    assert bars["x"] == ["B", "A"] and bars["series"][0]["values"] == [20, 17]
    downloads = [op["props"] for op in ops if op.get("kind") == "table_download"]
    assert [(d["table_id"], d["format"]) for d in downloads] == [("k:rows", "xlsx"), ("k:rows", "csv")]
    for invalid in ({}, event(bars, -1), event(bars, True), event(bars, 0, 1), event(bars, 2)):
        with pytest.raises(ValueError):
            app.prepare({"k:areas": invalid})
    ops.clear()
    app.update(app.prepare({"k:areas": event(bars, 0)}))
    assert metrics(ops) == {"Total": "20", "Count": "1"}
    assert leaf(ops, "rows")["rows"] == 1 and leaf(ops, "detail")["x"] == [1]
    assert work(app)["scans"] == 1 and work(app)["aggregate_plans"] == 2
    ops.clear()
    app.update(app.prepare({"k:month": "2"}))
    assert metrics(ops) == {"Total": "0", "Count": "0"}
    assert leaf(ops, "areas")["missing_selection"] == "B"
    assert leaf(ops, "rows")["rows"] == 0 and not leaf(ops, "detail")["x"]
    assert work(app)["scans"] == 2 and work(app)["aggregate_plans"] == 3
    assert len([op for op in ops if op["op"] == "table"]) == 1
    with pytest.raises(ValueError, match="Stale"):
        app.prepare({"k:areas": event(bars, 0)})
    app.update(app.prepare({"k:areas": event(leaf(ops, "areas"))}))
    assert metrics(ops) == {"Total": "200", "Count": "1"}
    assert work(app)["scans"] == 2 and work(app)["aggregate_plans"] == 4
    app.update(app.prepare({"k:month": "1"}))
    assert metrics(ops) == {"Total": "37", "Count": "3"}


def test_row_selection_follows_ids_not_positions_and_sends_no_second_table(mount):
    app, ops = mount(
        """
        import palier as p
        import polars as pl
        v = p.select("Version", [1,2,3], key="v")
        d = p.data(pl.DataFrame({"v":[1,1,2,2,3], "id":[10,20,20,10,30]})).where(v=v)
        t = p.table(d, row_key="id", key="t")
        p.text(p.derived(lambda: t.selection().keys))
        p.metric("IDs", d.where(id=t.selection).sum("id"))
    """,
        inspect=True,
    )
    original = leaf(ops, "t")
    before = work(app)["table_bytes"]
    ops.clear()
    app.update(app.prepare({"k:t": event(original, 1)}))
    assert ops[-2]["props"]["body"] == "(20,)" and metrics(ops)["IDs"] == "20"
    assert not any(op["op"] == "table" for op in ops) and work(app)["table_bytes"] == before
    app.update(app.prepare({"k:v": "2"}))
    assert leaf(ops, "t")["value"]["selection"]["rows"] == [0]
    with pytest.raises(ValueError, match="Stale"):
        app.prepare({"k:t": event(original, 1)})
    app.update(app.prepare({"k:v": "3"}))
    assert leaf(ops, "t")["value"]["selection"]["rows"] == []
    app.update(app.prepare({"k:v": "1"}))
    assert leaf(ops, "t")["value"]["selection"]["rows"] == []


@pytest.mark.parametrize("ids", [[1, 1], [1, None], [0.1, 0.2]])
def test_invalid_row_keys_are_never_selectable(mount, error_detail, ids):
    app, ops = mount(f"""
        import palier as p
        import pyarrow as pa
        p.table(pa.table({{"id":{ids!r}}}), row_key="id", key="t")
        p.text("Healthy sibling")
    """)
    assert ops[1]["kind"] == "error" and "row_key" in error_detail(ops[1])
    assert ops[2]["props"]["body"] == "Healthy sibling"
    with pytest.raises(ValueError):
        app.prepare({"k:t": {"selection": {"rows": []}}})


def test_named_and_automatic_measures_fuse_widen_sums_and_isolate_bad_columns(mount, error_detail):
    app, ops = mount(
        """
        import palier as p
        import polars as pl
        d = p.data(pl.DataFrame({"n": [2_000_000_000, 2_000_000_000], "k": ["a", "a"]},
                                schema_overrides={"n": pl.Int32}))
        stats = d.aggregate(total=p.sum("n"), rows=p.count())
        p.metric("Rows", stats["rows"])
        p.metric("Bad", d.sum("missing"))
        p.metric("Total", stats["total"])
        p.metric("Total again", d.sum("n"))
        p.bar(d, x="k", y="n", key="chart")
    """,
        inspect=True,
    )
    assert metrics(ops) == {"Rows": "2", "Total": "4000000000", "Total again": "4000000000"}
    assert "missing" in next(error_detail(op) for op in ops if op.get("kind") == "error")
    assert leaf(ops, "chart")["series"][0]["values"] == [4_000_000_000]
    assert work(app)["aggregate_plans"] == 1 and work(app)["aggregates"] == 2


def test_view_projection_only_uses_a_previously_published_parent(mount, monkeypatch):
    monkeypatch.setenv("PALIER_TABLE_SLICES", "1")
    app, ops = mount(
        """
        import palier as p
        import polars as pl
        version = p.select("Version", [1,2], key="version")
        d = p.data(pl.DataFrame({"v":[1,1,1,2,2], "id":[1,2,3,4,5], "a":["x","y","x","y","x"],
                                 "__palier_position":[10,20,30,40,50]})).where(v=version)
        c = p.bar(d, x="a", y="id", select="a", key="chart")
        view = d.where(a=c.selection)
        p.table(view, row_key="id", key="t")
        p.table(view.sort("id", descending=True), key="sorted")
    """,
        inspect=True,
    )
    root = leaf(ops, "t")["ref"]
    chart = leaf(ops, "chart")
    assert [c["name"] for c in leaf(ops, "t")["columns"]] == ["v", "id", "a", "__palier_position"]
    ops.clear()
    app.update(app.prepare({"k:chart": event(chart, 0)}))
    (take,) = [op for op in ops if op["op"] == "table_slice"]
    assert take["base_table"] == take["previous_table"] == root
    assert list(memoryview(take["blob"]).cast("I")) == [0, 2]
    first = take["ref"]
    assert leaf(ops, "t")["ref"] == first != root
    assert [op["ref"] for op in ops if op["op"] == "table"] == [leaf(ops, "sorted")["ref"]]
    ops.clear()
    app.update(app.prepare({"k:chart": event(chart, 1)}))
    (take,) = [op for op in ops if op["op"] == "table_slice"]
    assert take["base_table"] == root and take["previous_table"] == first
    assert list(memoryview(take["blob"]).cast("I")) == [1]
    ops.clear()
    app.update(app.prepare({"k:chart": event(chart)}))
    (take,) = [op for op in ops if op["op"] == "table_slice"]
    assert take["ref"] == root and not len(take["blob"])
    assert work(app)["table_slices"] == 3 and work(app)["slice_bytes"] == 12
    ops.clear()
    # Incoming selection and version change together. Never transfer other rows.
    app.update(app.prepare({"k:version": "2", "k:chart": event(chart, 1)}))
    assert not any(op["op"] == "table_slice" for op in ops)
    assert [
        pa.ipc.open_stream(op["blob"]).read_all()["id"].to_pylist() for op in ops if op["op"] == "table"
    ] == [[4]]
    ops.clear()
    app.update(app.prepare({"k:chart": event(chart)}))
    assert not any(op["op"] == "table_slice" for op in ops)
    assert leaf(ops, "t")["rows"] == 2


def test_local_plan_is_never_rebound_to_a_second_session_or_a_disposed_owner():
    from palier.reactive import ReactiveError

    one, two = Runtime(), Runtime()
    with one.mount():
        private = p.data(pa.table({"id": [1, 2]}))
    with two.mount():
        for attempt in (
            private.to_arrow,
            lambda: private.distinct("id"),
            private.count,
            lambda: private.where(id=1),
        ):
            with pytest.raises(ReactiveError, match="cross sessions"):
                attempt()
    one.close()
    with pytest.raises(ReactiveError, match="disposed"):
        private.distinct("id")
    two.close()


@pytest.mark.parametrize("agg", ["mean", "min", "max"])
def test_ranked_categories_put_null_measures_last(mount, agg):
    _, ops = mount(f"""
        import palier as p
        import polars as pl
        d = p.data(pl.DataFrame({{"a": ["x","y","z"], "v": [10.,None,30.]}}))
        p.bar(d, x="a", y="v", agg={agg!r}, order="value", select="a", key="chart")
    """)
    props = leaf(ops, "chart")
    assert props["x"] == ["z", "x", "y"]
    assert props["series"][0]["values"] == [30, 10, None]


@pytest.mark.parametrize("args", ["", ", y=None", ", y='count'"])
def test_category_counts_include_null_group_and_alias_collision(mount, args):
    app, ops = mount(f"""
        import palier as p
        import polars as pl
        d = p.data(pl.DataFrame({{"count": ["x", "y", "x", None]}}))
        chart = p.bar(d, x="count", agg="count", key="c", select="count"{args})
        p.metric("Count", d.where(count=chart.selection).count())
    """)
    props = leaf(ops, "c")
    assert props["series"][0]["values"] == [2, 1, 1]
    assert props["series"][0]["name"] != "count"
    app.update(app.prepare({"k:c": event(props, 2)}))
    assert metrics(ops)["Count"] == "1"
