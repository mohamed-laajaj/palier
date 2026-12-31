"""The examples help() prints run, and the surprising contracts it states are true."""

import inspect
import pydoc
import textwrap

import palier as p
import pytest

EXAMPLES = {
    name: textwrap.dedent(text.split("\nExample:\n\n", 1)[1])
    for name in p.__all__
    if "\nExample:\n\n" in (text := inspect.getdoc(getattr(p, name)) or "")
}


def test_starting_widgets_show_an_example():
    assert {"slider", "toggle", "card", "sidebar", "command", "query", "table", "bar", "download"} <= set(EXAMPLES)


@pytest.mark.parametrize("name", EXAMPLES)
def test_help_example_runs(name, mount, causes):
    pytest.importorskip("polars")
    app, ops = mount("import palier as p\n" + EXAMPLES[name])
    app.settle()
    button = next((op["id"] for op in ops if op.get("kind") == "button"), None)
    if button:
        app.update(app.prepare({button: True}, intent="help"))
        app.settle()
    assert not causes and not [op for op in ops if op.get("kind") == "error"]
    assert EXAMPLES[name].splitlines()[0] in pydoc.render_doc(getattr(p, name), renderer=pydoc.plaintext)
    if name == "command":
        assert [op["props"]["body"] for op in ops if op.get("kind") == "text"][-1] == "Saved 1"
    if name == "bar":  # nothing is selected: .filtered holds every row
        assert [op["props"]["rows"] for op in ops if op.get("kind") == "dataframe"][-1] == 2


def test_help_states_the_starting_values(mount):
    _, ops = mount(
        'import palier as p\np.number("a", min=3)\np.number("b", max=-4)\np.number("c")\np.slider("d", 5, 9)'
    )
    assert [op["props"]["value"] for op in ops if op.get("kind") in ("number_input", "slider")] == [3, -4, 0, 5]


@pytest.mark.parametrize(
    ("source", "refusal"),
    [
        ('on = p.toggle("t")\nif on():\n    p.text("x")', "inside @derived or @view"),
        ('n = p.number("n", 2)\np.text(f"{n()} units")', "inside @derived or @view"),
        ('p.slider("a", 0, 10, 3, 2)', "step grid"),
        ('p.input("a", "abcdef", max_chars=3)', "not a valid text"),
        ('p.upload("f", max_bytes=200 << 20)', "100 MiB"),
        ('p.bar({"x": ["a"], "y": [1]}, x="x", y="y", agg="mean")', "p.data"),
    ],
    ids=["toggle-top-level", "read-top-level", "slider-grid", "max-chars", "upload-size", "chart-agg"],
)
def test_help_states_a_real_refusal(source, refusal, mount, causes):
    pytest.importorskip("polars")
    app, _ = mount("import palier as p\n" + source)
    app.settle()
    assert any(refusal in str(error) for _, error in causes), causes
