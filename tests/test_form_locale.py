"""Locale-aware default form labels, explicit overrides, submission and static HTML export (PAL-071)."""

from __future__ import annotations

import inspect
import textwrap

import palier as p
import pytest
from palier.export import export_html


def _submit_button(ops: list[dict], key: str = "save") -> dict:
    return next(
        op["props"] for op in reversed(ops) if op.get("id") == f"k:{key}" and op.get("op") == "set"
    )


def _text_body(ops: list[dict]) -> str:
    text_id = next(op["id"] for op in reversed(ops) if op.get("kind") == "text")
    return next(
        op["props"]["body"]
        for op in reversed(ops)
        if op.get("id") == text_id and "body" in op.get("props", {})
    )


@pytest.mark.parametrize(
    ("project_toml", "page_call", "expected"),
    [
        ("", "", "Submit"),
        ("", 'p.page(locale="en-GB")', "Submit"),
        ('[ui]\nlocale = "de"\n', "", "Submit"),
        ("", 'p.page(locale="fr")', "Valider"),
        ('[ui]\nlocale = "fr-FR"\n', "", "Valider"),
        ('[ui]\nlocale = "fr"\n', 'p.page(locale="en")', "Submit"),
    ],
)
def test_form_default_label_follows_effective_locale_live_and_exported(
    tmp_path, mount, project_toml, page_call, expected
):
    if project_toml:
        (tmp_path / "palier.toml").write_text(project_toml, encoding="utf-8")
    source = textwrap.dedent(f"""
        import palier as p
        {page_call}
        @p.command
        def save(data):
            return data["note"]
        with p.form(on_submit=save, key="save"):
            p.input("Note", value="ok", key="note")
        p.text(save.result)
    """)
    _, ops = mount(source)
    props = _submit_button(ops)
    assert props["label"] == expected
    assert props["command"] is True

    doc, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert f'<button type="button" class="button pal-btn primary" disabled>{expected}</button>' in doc


def test_form_signature_preserves_public_str_annotation():
    param = inspect.signature(p.form).parameters["label"]
    assert isinstance(param.default, str)
    assert repr(param.default) == "'Submit'"
    assert param.annotation in ("str", str)


@pytest.mark.parametrize(
    ("page_call", "explicit_label", "as_kwarg"),
    [
        ('p.page(locale="en")', "Valider", False),
        ('p.page(locale="en")', "Valider", True),
        ('p.page(locale="fr")', "Submit", False),
        ('p.page(locale="en")', "Place order", False),
        ('p.page(locale="fr")', "Enregistrer", False),
    ],
)
def test_form_preserves_explicit_author_labels_live_and_exported(
    tmp_path, mount, page_call, explicit_label, as_kwarg
):
    arg = f"label={explicit_label!r}, " if as_kwarg else f"{explicit_label!r}, "
    source = textwrap.dedent(f"""
        import palier as p
        {page_call}
        @p.command
        def save(data):
            return data["note"]
        with p.form({arg}on_submit=save, key="save"):
            p.input("Note", value="v", key="note")
    """)
    _, ops = mount(source)
    assert _submit_button(ops)["label"] == explicit_label

    doc, _ = export_html(source, str(tmp_path / "app.py"), strict=True)
    assert f'<button type="button" class="button pal-btn primary" disabled>{explicit_label}</button>' in doc


@pytest.mark.parametrize(("locale", "expected_label"), [("en", "Submit"), ("fr", "Valider")])
def test_form_submission_handles_one_and_multiple_events(mount, locale, expected_label):
    app, ops = mount(f"""
        import palier as p
        p.page(locale={locale!r})
        log = p.state([])
        @p.command
        def save(data):
            entries = [*log.peek(), f"{{data['note']}}:{{data['qty']}}"]
            log.set(entries)
            return "|".join(entries)
        with p.form(on_submit=save, key="save"):
            p.input("Note", value="", key="note")
            p.number("Qty", value=1, min=1, max=10, key="qty")
        p.text(p.derived(lambda: save.result() or "empty"))
    """)
    assert _submit_button(ops)["label"] == expected_label
    assert _text_body(ops) == "empty"

    app.update(app.prepare({"k:save": {"k:note": "first", "k:qty": 2}}, intent="sub-1"))
    assert _text_body(ops) == "first:2"

    app.update(app.prepare({"k:save": {"k:note": "second", "k:qty": 5}}, intent="sub-2"))
    assert _text_body(ops) == "first:2|second:5"

    with pytest.raises(ValueError):
        app.prepare({"k:save": {"k:note": "dup", "k:qty": 1}}, intent="sub-2")
