import re
import textwrap

import pytest


@pytest.fixture
def causes():
    """(element id, exception) for each failure, as the operator's process sees them."""
    from palier.diagnostics import observing, original

    seen = []
    with observing(lambda error, element: seen.append((element, original(error)))):
        yield seen


@pytest.fixture
def reported_errors():
    return {}


@pytest.fixture
def error_detail(reported_errors):
    """Check the private cause for this exact public error, never a later one with the same id."""
    def describe(op):
        assert op["kind"] == "error"
        original, cause = reported_errors[id(op)]
        assert original is op
        assert re.fullmatch(
            r"(?:This content could not be loaded\. Reference:|Ce contenu n’a pas pu être chargé\. Référence :) E-[0-9A-F]{8}",
            op["props"]["body"],
        )
        return f"{type(cause).__name__}: {cause}"

    return describe


@pytest.fixture
def mount(tmp_path, causes, reported_errors):
    """Capture the exact operations received by the visitor; causes are separate."""
    from palier.ui.session import Program, ReactiveSession

    sessions = []

    def start(source, publish=None, **options):
        ops = []

        def record(op):
            if publish is not None:
                publish(op)
            if op.get("kind") == "error":
                cause = next((exc for ident, exc in reversed(causes) if ident == op["id"]), None)
                if cause is not None:
                    reported_errors[id(op)] = (op, cause)
            ops.append(op)

        path = tmp_path / "app.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        app = Program.load(path)
        session = ReactiveSession(app, record, **options)
        sessions.append(session)
        session.run()
        return session, ops

    yield start
    for session in sessions:
        session.close()
