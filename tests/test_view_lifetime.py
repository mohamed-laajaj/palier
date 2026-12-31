"""Bindings and filter actions belong to the visible, committed view."""

import sys

import pytest
from test_keep_alive import latest, update


@pytest.mark.parametrize("retained_domain", [False, True])
def test_leaving_a_nested_view_does_not_normalize_its_parent(mount, retained_domain):
    root_menu = 'p.select("Root", lambda: ["North", "South"], bind=chosen, key="root")'
    app, ops = mount(f"""
        import palier as p
        opened = p.toggle("Open", True, key="open")
        chosen = p.state("North")
        p.metric("Choice", chosen, key="choice")
        {root_menu if retained_domain else ""}
        @p.view
        def panel():
            @p.view
            def details():
                if opened():
                    p.select("Territory", lambda: ["North"] if opened() else ["South"],
                             bind=chosen, key="territory")
    """)
    assert latest(ops, "choice")["value"] == "North"
    ops.clear()
    update(app, open=False)
    assert "k:territory" not in app.screen.controls
    assert len(app.screen.runtime.inspect()["domains"]) == int(retained_domain)
    assert [op["props"]["value"] for op in ops if op.get("id") == "k:choice"] == []
    update(app, open=True)
    assert latest(ops, "territory")["value"] == "North"


@pytest.mark.parametrize("reference", ["city", "p.derived(lambda: city())"], ids=["direct", "derived"])
def test_remounted_menu_settles_its_own_reader_but_cannot_write_after_exit(mount, monkeypatch, reference):
    pairs = []
    monkeypatch.setitem(sys.modules, "_lifetime_pairs", pairs)
    app, ops = mount(f"""
        import palier as p, _lifetime_pairs as pairs
        stock = {{("EU", "Lyon"): 3, ("US", "NYC"): 7}}
        region = p.select("Region", ["EU", "US"], key="region")
        opened = p.toggle("Open", True, key="open")
        city = p.state("Lyon")
        read_city = {reference}
        p.metric("City", city, key="city_out")
        @p.view
        def panel():
            current = read_city()
            if opened():
                p.select("City", lambda: ["Lyon"] if region() == "EU" else ["NYC"], bind=city, key="city")
                pair = region(), current
                pairs.append(pair)
                p.metric("Stock", stock[pair], key="stock")
            else:
                p.metric("Archived stock", {{"NYC": 99}}[current], key="archive")
            p.metric("Current", current, key="current")
    """)
    pairs.clear()
    ops.clear()
    update(app, region="US")
    assert pairs == [("US", "NYC")]
    assert latest(ops, "stock")["value"] == "7"
    assert [op["props"]["value"] for op in ops if op.get("id") == "k:city_out"] == ["NYC"]
    ops.clear()
    update(app, region="EU", open=False)
    assert "k:city" not in app.screen.controls
    assert latest(ops, "current")["value"] == "NYC"
    assert latest(ops, "archive")["value"] == "99"
    assert not any(op.get("id") == "k:city_out" for op in ops)


@pytest.mark.parametrize("lookup", ["stock[place]", "stock.get(place, -1)"], ids=["strict", "fallback"])
def test_history_restores_the_explicit_choice_across_a_menu_remount(mount, lookup):
    app, ops = mount(f"""
        import palier as p
        region = p.select("Region", ["EU", "US"], key="region", url="region")
        city = p.state("Lyon")
        stock = {{("EU", "Lyon"): 3, ("US", "NYC"): 7, ("US", "Boston"): 9}}
        p.metric("City", city, key="city_out")
        @p.view
        def panel():
            p.select("City", lambda: ["Lyon"] if region() == "EU" else ["NYC", "Boston"],
                     bind=city, key="city", url="city")
            place = region(), city()
            p.metric("Stock", {lookup}, key="stock")
    """)
    for query, city, stock in [
        ({"region": ["US"], "city": ["Boston"]}, "Boston", "9"),
        ({"region": ["EU"]}, "Lyon", "3"),
    ]:
        ops.clear()
        app.update(app.prepare({"__palier_popstate__": query}))
        for key, value in [("city_out", city), ("stock", stock)]:
            published = [op["props"]["value"] for op in ops if op.get("id") == "k:" + key and op["op"] == "set"]
            assert published == [value]


def test_surviving_domains_settle_before_a_siblings_structural_read(mount, monkeypatch):
    seen = []
    monkeypatch.setitem(sys.modules, "_lifetime_reads", seen)
    app, _ = mount("""
        import palier as p, _lifetime_reads as seen
        step = p.slider("Step", 1, 3, 1, key="step")
        choice, other = p.state("North"), p.state("x")
        @p.derived
        def display():
            pair = step(), choice()
            seen.append(pair)
            return pair
        eligible = p.derived(lambda: step() > 0)
        @p.view
        def reader():
            display()
            p.select("Other", lambda: ["x"] if step() == 1 else ["y"], bind=other)
        @p.view
        def choices():
            if eligible():
                p.select("Choice", lambda: ["North"] if step() == 1 else ["South"], bind=choice)
    """)
    seen.clear()
    update(app, step=2)
    assert seen == [(2, "South")]


@pytest.mark.parametrize("keep", [False, True])
def test_root_metric_retargets_its_filter_without_a_value_change(mount, keep):
    app, ops = mount(f"""
        import palier as p
        data = p.data([{{"r": "North", "v": 1}}, {{"r": "South", "v": 5}}])
        chosen = p.state(p.Selection(("North",)))
        p.metric("Sales", data.where(r=chosen).sum("v"), key="total")
        def chart(key):
            p.bar(data, x="r", y="v", select="r", bind=chosen, key=key)
        p.navigation({{"A": lambda: chart("a"), "B": lambda: chart("b"), "Empty": lambda: None}},
                     keep_alive={keep!r})
    """)
    assert latest(ops, "total")["filter_sources"] == ["k:a"]
    versions = {"k:a": latest(ops, "a")["data_version"]}
    for page, expected in [(1, ["k:b"]), (2, []), (0, ["k:a"])]:
        ops.clear()
        update(app, page=page)
        sets = [op["props"] for op in ops if op.get("id") == "k:total"]
        assert [(props["value"], props.get("filter_sources", [])) for props in sets] == [("1", expected)]
        versions.update({op["id"]: op["props"]["data_version"] for op in ops if op.get("kind") == "chart"})
    source = latest(ops, "total")["filter_sources"][0]
    # This is the versioned payload issued by the visible clear-filter chip.
    app.update(app.prepare({source: {"data_version": versions[source], "selection": {"rows": []}}}))
    assert latest(ops, "total")["value"] == "6"
