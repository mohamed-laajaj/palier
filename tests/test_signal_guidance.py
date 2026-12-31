"""Guidance for signal string interpolation and async command state boundaries."""

from __future__ import annotations

import logging
import re
import textwrap
from uuid import uuid4

import palier as p
import pytest
from palier.cli import main
from palier.export import ExportScriptError, export_html
from palier.reactive import ReactiveError, Runtime
from palier.ui.query import QueryUnavailable

PUBLIC_COMMAND_ERROR = re.compile(r"^Command failed\. Reference: E-[0-9A-F]{8}$")


def test_signal_string_interpolation_fails_clearly_and_preserves_repr(caplog):
    runtime = Runtime()
    fmt_tpl, pct_tpl = "Hello {}", "Hello %s"
    repr_fmt_tpl, repr_pct_tpl = "{!r}", "%r"
    with runtime.mount():
        name = p.state("World")
        greeting = p.derived(lambda: f"Hello {name()}")
        for target in (name, greeting):
            for bad in (
                lambda s=target: f"Hello {s}",
                lambda s=target: f"{s:>10}",
                lambda s=target: format(s, ">10"),
                lambda s=target: fmt_tpl.format(s),
                lambda s=target: pct_tpl % s,
                lambda s=target: str(s),
            ):
                with pytest.raises(ReactiveError) as failure:
                    bad()
                message = str(failure.value)
                assert "reference" in message and "signal()" in message and "repr(signal)" in message
            text = repr(target)
            assert "object at 0x" in text and "World" not in text
            assert f"{target!r}" == text and f"{[target]}" == f"[{text}]"
            assert repr_fmt_tpl.format(target) == text and repr_pct_tpl % target == text
        with caplog.at_level(logging.INFO, logger="palier.test.guidance"):
            logging.getLogger("palier.test.guidance").info("debug signal=%r", name)
        assert repr(name) in caplog.text
        assert greeting.peek() == "Hello World"
    runtime.close()


def test_signal_fstring_rejected_in_export_and_session_while_outputs_work(
    tmp_path, mount, error_detail, capsys
):
    bad_file = tmp_path / "bad.py"
    bad_out = tmp_path / "bad.html"
    bad_source = 'import palier as p\nname = p.input("Name", "World", key="name")\np.text(f"Hello {name}")\n'
    bad_file.write_text(bad_source, encoding="utf-8")
    with pytest.raises(ExportScriptError) as failure:
        export_html(bad_source, str(bad_file))
    assert "reference" in str(failure.value) and "repr(signal)" in str(failure.value)

    with pytest.raises(SystemExit) as cli_exit:
        main(["export", "html", str(bad_file), "-o", str(bad_out)])
    assert cli_exit.value.code != 0 and not bad_out.exists()
    stderr = capsys.readouterr().err
    assert "reference" in stderr and "object at 0x" not in stderr

    good_source = (
        'import palier as p\n'
        'name = p.input("Name", "World", key="name")\n'
        'p.text(name)\n'
        'p.text(p.derived(lambda: f"Hello {name()}"))\n'
    )
    html, _ = export_html(good_source, str(tmp_path / "good.py"))
    assert "Hello World" in html and "object at 0x" not in html

    app, ops = mount(
        """
        import palier as p
        name = p.input("Name", "World", key="name")
        p.text(name)
        p.text(p.derived(lambda: f"Hello {name()}"))
        p.text(p.derived(lambda: f"Broken {name}"))
        """
    )
    app.settle()
    errors = [op for op in ops if op.get("kind") == "error"]
    assert len(errors) == 1
    detail = error_detail(errors[0])
    assert "ReactiveError" in detail and "signal()" in detail and "repr(signal)" in detail
    assert "World" not in errors[0]["props"]["body"]

    texts = {op["id"]: op["props"]["body"] for op in ops if op.get("kind") == "text"}
    assert set(texts.values()) == {"World", "Hello World"}
    app.update(app.prepare({"k:name": "Ada"}))
    app.settle()
    texts = {op["id"]: op["props"]["body"] for op in ops if op.get("kind") == "text"}
    assert set(texts.values()) == {"Ada", "Hello Ada"}


@pytest.mark.parametrize(
    ("body", "expected_phrase"),
    [
        ("return count()", "cannot read live signals"),
        ("return count.peek()", "cannot read live signals"),
        ("await asyncio.sleep(0)\nreturn count.peek()", "cannot read live signals"),
        ("count.set(1)", "cannot mutate state"),
        ("await asyncio.sleep(0)\ncount.set(1)", "cannot mutate state"),
        ("await asyncio.to_thread(count.set, 1)", "cannot mutate state"),
        ("count.set(count() + 1)", "cannot read live signals"),
    ],
)
def test_async_command_state_access_fails_with_actionable_private_guidance(
    mount, causes, body, expected_phrase
):
    secret = "SECRET-TOKEN-999"
    indented = textwrap.indent(body, "    ")
    source = (
        "import asyncio\n"
        "import palier as p\n\n"
        'count = p.number("Count", 0, key="count")\n'
        f"note = p.state({secret!r})\n\n"
        "@p.command\n"
        "async def act():\n"
        "    _ = note\n"
        f"{indented}\n\n"
        'p.button("Run", command=act, key="run")\n'
    )
    app, ops = mount(source)
    app.settle()
    app.update(app.prepare({"k:run": True}, intent=uuid4().hex))
    app.settle()

    button_op = [op for op in ops if op.get("id") == "k:run"][-1]
    public_error = button_op["props"]["error"]
    assert PUBLIC_COMMAND_ERROR.fullmatch(public_error)
    assert secret not in public_error
    assert app.screen.controls["k:count"].state.peek() == 0

    assert len(causes) == 1
    cause = causes[0][1]
    assert isinstance(cause, ReactiveError)
    message = str(cause)
    assert expected_phrase in message
    assert "command.result" in message
    assert "synchronous @p.command" in message
    assert "peek" not in message.lower()
    assert "session thread" not in message.lower()


def test_async_form_command_state_mutation_gives_clear_guidance(mount, causes):
    app, ops = mount(
        """
        import palier as p

        saved = p.state("")

        @p.command
        async def submit(fields):
            saved.set(fields["note"])

        with p.form("Save", on_submit=submit, key="save_form"):
            p.input("Note", "draft", key="note")
        p.text(p.derived(lambda: submit.error() or "ok"))
        """
    )
    app.settle()
    app.update(app.prepare({"k:save_form": {"k:note": "updated"}}, intent=uuid4().hex))
    app.settle()

    public_error = [op["props"]["body"] for op in ops if op.get("kind") == "text"][-1]
    assert PUBLIC_COMMAND_ERROR.fullmatch(public_error)
    assert len(causes) == 1 and isinstance(causes[0][1], ReactiveError)
    message = str(causes[0][1])
    assert "cannot mutate state" in message and "command.result" in message
    assert "session thread" not in message.lower()


def test_sync_command_async_result_and_query_snapshot_remain_intact(mount, causes):
    app, ops = mount(
        """
        import asyncio
        import palier as p

        calls = [0]
        count = p.number("Count", 1, key="count")

        @p.query(inputs={"n": count})
        async def quote(n):
            calls[0] += 1
            return n * 10 + calls[0]

        @p.query
        async def slow():
            await asyncio.sleep(5)
            return "never"

        p.metric("Quote", quote, key="quote")

        @p.command
        def inc():
            count.set(count() + 1)

        @p.command(invalidates=[quote])
        async def submit(current):
            await asyncio.sleep(0)
            return f"n={current},q={quote()}"

        @p.command
        async def peek_query():
            return quote.peek()

        @p.command
        async def read_unavailable():
            return slow()

        p.button("Inc", command=inc, key="inc")
        p.button("Submit", command=submit, args=(count,), key="submit")
        p.button("PeekQuery", command=peek_query, key="peek_q")
        p.button("Slow", command=read_unavailable, key="slow_btn")
        p.metric("Result", p.derived(lambda: submit.result() or "idle"), key="result")
        """
    )
    app.settle()
    assert [op for op in ops if op.get("id") == "k:quote"][-1]["props"]["value"] == "11"

    # Synchronous command reads and mutates state normally.
    app.update(app.prepare({"k:inc": True}, intent=uuid4().hex))
    app.settle()
    assert app.screen.controls["k:count"].state.peek() == 2
    assert [op for op in ops if op.get("id") == "k:quote"][-1]["props"]["value"] == "22"

    # Async command uses args=, reads ready query snapshot, returns result, and invalidates.
    app.update(app.prepare({"k:submit": True}, intent=uuid4().hex))
    app.settle()
    assert [op for op in ops if op.get("id") == "k:result"][-1]["props"]["value"] == "n=2,q=22"
    assert [op for op in ops if op.get("id") == "k:quote"][-1]["props"]["value"] == "23"
    assert not causes

    # Peeking a query inside an async command points to query() / args=, not session thread.
    app.update(app.prepare({"k:peek_q": True}, intent=uuid4().hex))
    app.settle()
    peek_btn = [op for op in ops if op.get("id") == "k:peek_q"][-1]
    assert PUBLIC_COMMAND_ERROR.fullmatch(peek_btn["props"]["error"])
    assert len(causes) == 1 and isinstance(causes[0][1], ReactiveError)
    assert "cannot read live signals" in str(causes[0][1]) and "query()" in str(causes[0][1])
    assert "session thread" not in str(causes[0][1]).lower()

    # Unavailable @p.query read inside async command remains QueryUnavailable (distinct refusal).
    app.update(app.prepare({"k:slow_btn": True}, intent=uuid4().hex))
    app.settle()
    slow_btn = [op for op in ops if op.get("id") == "k:slow_btn"][-1]
    assert "args=" in slow_btn["props"]["error"]
    assert len(causes) == 2 and isinstance(causes[1][1], QueryUnavailable)
