import textwrap

import pytest


@pytest.fixture
def causes():
    """(element id, exception) for each failure, as the operator's process sees them."""
    from palier.diagnostics import observing

    seen = []
    with observing(lambda error, element: seen.append((element, error))):
        yield seen


@pytest.fixture
def mount(tmp_path, causes):
    """Capture the exact operations received by the visitor; causes are separate."""
    from palier.ui.session import Program, ReactiveSession

    sessions = []

    def start(source, publish=None, **options):
        ops = []

        def record(op):
            if publish is not None:
                publish(op)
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
