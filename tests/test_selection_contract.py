"""Selection sentinel display, collision disambiguation and initial choice contracts (PAL-080, PAL-085)."""

from __future__ import annotations

import textwrap

import palier as p
import pytest
from palier.export import export_html


def _props(ops: list[dict], key: str) -> dict:
    return next(
        op["props"] for op in reversed(ops) if op.get("id") == f"k:{key}" and op.get("op") == "set"
    )


def _metric(ops: list[dict], label: str) -> str:
    return next(
        op["props"]["value"]
        for op in reversed(ops)
        if op.get("kind") == "metric" and op["props"].get("label") == label
    )


def _text(ops: list[dict]) -> str:
    return next(op["props"]["body"] for op in reversed(ops) if op.get("kind") == "text")


@pytest.mark.parametrize(
    ("project_toml", "page_call", "expected_label"),
    [
        ("", "", "All"),
        ("", 'p.page(locale="fr")', "Tous"),
        ('[ui]\nlocale = "fr-FR"\n', "", "Tous"),
        ('[ui]\nlocale = "de"\n', "", "All"),
    ],
)
def test_select_all_sentinel_is_localized_and_never_exposes_internal_name(
    tmp_path, mount, project_toml, page_call, expected_label
):
    pytest.importorskip("polars")
    if project_toml:
        (tmp_path / "palier.toml").write_text(project_toml, encoding="utf-8")
    source = f"""
        import palier as p
        {page_call}
        d = p.data({{"channel": ["Web", "Store", "Web"]}})
        ch = p.select("Channel", [p.ALL, "Web", "Store"], key="ch")
        p.metric("Rows", d.where(channel=ch).count())
        p.text(p.derived(lambda: f"is_all={{ch() is p.ALL}}"))
    """
    app, ops = mount(source)
    props = _props(ops, "ch")
    assert props["options"] == [expected_label, "Web", "Store"]
    assert props["value"] == expected_label
    assert _metric(ops, "Rows") == "3"
    assert _text(ops) == "is_all=True"
    assert "_Predicate" not in str(p.ALL) and "_Predicate" not in repr(p.ALL)
    assert "_Predicate" not in str(p.NULL) and "_Predicate" not in repr(p.NULL)

    app.update(app.prepare({"k:ch": "Web"}))
    assert _metric(ops, "Rows") == "2" and _text(ops) == "is_all=False"
    app.update(app.prepare({"k:ch": expected_label}))
    assert _metric(ops, "Rows") == "3" and _text(ops) == "is_all=True"

    doc, _ = export_html(textwrap.dedent(source), str(tmp_path / "app.py"), strict=True)
    assert "_Predicate" not in doc and f"<span>{expected_label}</span>" in doc


@pytest.mark.parametrize(
    ("locale_line", "data_all", "sentinel_label"),
    [
        ("", "All", "(All)"),
        ('p.page(locale="fr")', "Tous", "(Tous)"),
    ],
)
def test_select_all_disambiguates_literal_data_and_sentinel_collisions(
    mount, locale_line, data_all, sentinel_label
):
    pytest.importorskip("polars")
    app, ops = mount(f"""
        import palier as p
        {locale_line}
        d = p.data({{"channel": [{data_all!r}, "Web", "Store"]}})
        ch = p.select("Channel", [p.ALL, {data_all!r}, "Web", "Store"], key="ch")
        p.metric("Rows", d.where(channel=ch).count())
        p.text(p.derived(lambda: f"is_all={{ch() is p.ALL}}|val={{ch()!r}}"))
    """)
    props = _props(ops, "ch")
    assert props["options"] == [sentinel_label, data_all, "Web", "Store"]
    assert props["value"] == sentinel_label and _metric(ops, "Rows") == "3"

    app.update(app.prepare({"k:ch": data_all}))
    assert _metric(ops, "Rows") == "1" and _text(ops) == f"is_all=False|val={data_all!r}"
    app.update(app.prepare({"k:ch": sentinel_label}))
    assert _metric(ops, "Rows") == "3" and _text(ops).startswith("is_all=True|")


def test_select_all_live_collision_and_type_separation(mount, error_detail):
    app, ops = mount("""
        import palier as p
        step = p.slider("Step", 0, 1, 0, key="step")
        ch = p.select("Channel", lambda: [p.ALL, *(["Web"] if step() == 0 else ["All", "Web"])], key="ch")
        mix = p.select("Mix", [p.ALL, p.NULL, None, "NULL", "None", "All"], key="mix")
        p.text(p.derived(lambda: f"is_all={ch() is p.ALL}|mix={mix() is p.ALL}"))
    """)
    assert _props(ops, "ch")["options"] == ["All", "Web"] and _props(ops, "ch")["value"] == "All"
    mix_labels = _props(ops, "mix")["options"]
    assert len(mix_labels) == 6 and len(set(mix_labels)) == 6
    assert all("_Predicate" not in label for label in mix_labels)

    app.update(app.prepare({"k:step": 1}))
    assert _props(ops, "ch")["options"] == ["(All)", "All", "Web"]
    assert _props(ops, "ch")["value"] == "(All)" and _text(ops) == "is_all=True|mix=True"

    _, bad1 = mount('import palier as p\np.select("Ch", [p.ALL, "Web"], value="All")\n')
    assert any(op.get("kind") == "error" and "Invalid default selection" in error_detail(op) for op in bad1)
    _, bad2 = mount('import palier as p\np.select("Ch", ["All", "Web"], value=p.ALL)\n')
    assert any(op.get("kind") == "error" and "Invalid default selection" in error_detail(op) for op in bad2)


def test_select_initial_choice_preserves_none_and_preselection_contract(mount, error_detail):
    _, ops = mount("""
        import palier as p
        omitted = p.select("Omitted", ["Web", "Store"], key="omitted")
        explicit_none = p.select("None", ["Web", "Store"], value=None, key="none")
        explicit_value = p.select("Value", ["Web", "Store"], value="Store", key="value")
        with_all = p.select("AllFirst", [p.ALL, "Web", "Store"], value=None, key="all_first")
        bound = p.state(None)
        bound_none = p.select("BoundNone", ["Web", None, "Store"], bind=bound, key="bound_none")
        p.text(p.derived(lambda: repr((
            omitted(), explicit_none(), explicit_value(), with_all() is p.ALL, bound_none(),
        ))))
    """)
    assert _text(ops) == "('Web', 'Web', 'Store', True, None)"
    assert _props(ops, "omitted")["value"] == "Web"
    assert _props(ops, "none")["value"] == "Web"
    assert _props(ops, "value")["value"] == "Store"
    assert _props(ops, "all_first")["value"] == "All"
    assert _props(ops, "bound_none")["value"] == "None"

    _, empty_ops = mount('import palier as p\np.select("Empty", [])\n')
    assert any(op.get("kind") == "error" and "at least one option" in error_detail(op) for op in empty_ops)


def test_live_select_empty_then_filled_for_omitted_none_value_and_multiple(mount):
    app, ops = mount("""
        import palier as p
        opts = p.state([])
        s_omit = p.select("Omit", opts, key="omit")
        s_none = p.select("None", opts, value=None, key="none")
        s_val = p.select("Val", opts, value="Paris", key="val")
        s_multi_all = p.select("MultiAll", opts, multiple=True, key="m_all")
        s_multi_none = p.select("MultiNone", opts, multiple=True, empty="none", key="m_none")
        @p.command
        def fill():
            opts.set(["Lyon", "Paris"])
        @p.command
        def drop_paris():
            opts.set(["Lyon", "Bordeaux"])
        p.button("Fill", command=fill, key="fill")
        p.button("Drop", command=drop_paris, key="drop")
        p.text(p.derived(lambda: repr((
            s_omit(), s_none(), s_val(),
            (s_multi_all().keys, s_multi_all().empty),
            (s_multi_none().keys, s_multi_none().empty),
        ))))
    """)
    assert _text(ops) == "(None, None, None, ((), 'all'), ((), 'none'))"
    assert _props(ops, "omit")["disabled"] is True
    assert _props(ops, "none")["disabled"] is True
    assert _props(ops, "val")["disabled"] is True

    app.update(app.prepare({"k:fill": True}, intent="i1"))
    assert _text(ops) == "('Lyon', 'Lyon', 'Paris', ((), 'all'), ((), 'none'))"
    assert _props(ops, "omit")["disabled"] is False and _props(ops, "omit")["value"] == "Lyon"
    assert _props(ops, "val")["value"] == "Paris"
    assert _props(ops, "m_all")["value"] == []

    app.update(app.prepare({"k:drop": True}, intent="i2"))
    assert _text(ops) == "('Lyon', 'Lyon', 'Lyon', ((), 'all'), ((), 'none'))"

    app.update(app.prepare({"k:fill": True}, intent="i3"))
    assert _text(ops) == "('Lyon', 'Lyon', 'Paris', ((), 'all'), ((), 'none'))"


@pytest.mark.parametrize("options", ["[p.ALL, 'Web']", "lambda: [p.ALL, 'Web']"])
@pytest.mark.parametrize("empty", ["all", "none"])
def test_multiple_rejects_all_sentinel(mount, causes, options, empty):
    mount(f'import palier as p\np.select("Channel", {options}, multiple=True, empty={empty!r})\n')
    assert any(isinstance(exc, ValueError) and "p.ALL is not an option" in str(exc) for _, exc in causes)
