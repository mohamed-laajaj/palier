import textwrap

import pytest


@pytest.fixture
def mount(tmp_path):
    from palier.ui.session import Program, ReactiveSession

    sessions = []

    def start(source, **options):
        ops = []
        path = tmp_path / "app.py"
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        app = Program.load(path)
        session = ReactiveSession(app, ops.append, **options)
        sessions.append(session)
        session.run()
        return session, ops

    yield start
    for session in sessions:
        session.close()
