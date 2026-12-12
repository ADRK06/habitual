import contextlib

import pytest
from sqlalchemy import event

from habitual import create_app, db as _db, mailer
from habitual.config import TestConfig


@pytest.fixture
def app():
    app = create_app(TestConfig)
    with app.app_context():
        _db.create_all()
        yield app
        _db.drop_all()


@pytest.fixture
def db(app):
    return _db


@pytest.fixture
def client(app, monkeypatch):
    # Every test that makes requests through `client` gets a recording
    # fake mailer instead of the real one - no test should ever print via
    # the console provider or attempt a real network call. Tests that care
    # what was "sent" (a verification/reset link) read client.sent_emails;
    # everyone else is unaffected either way.
    sent = []

    def fake_send_email(to_email, subject, text_body, html_body=None):
        sent.append({"to": to_email, "subject": subject, "text": text_body, "html": html_body})
        return True

    monkeypatch.setattr(mailer, "send_email", fake_send_email)

    test_client = app.test_client()
    test_client.sent_emails = sent
    return test_client


@pytest.fixture
def count_queries(app):
    """`with count_queries() as queries:` runs the block with every SQL
    statement issued through this app's engine counted (one per execute,
    not per row/result) - call `queries()` after the block exits for the
    total. Engine-level (sqlalchemy.event, not SQLALCHEMY_ECHO), so it
    counts real round trips regardless of backend (SQLite in tests,
    Postgres for real) and never captures SQL text, just a count -
    that's deliberate: these are perf-regression guards (tests/
    test_query_budgets.py, the finalize_due_crowns backlog test), not SQL
    content assertions, which belong to the feature tests that already
    exist elsewhere."""
    @contextlib.contextmanager
    def _count_queries():
        count = 0

        def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            nonlocal count
            count += 1

        with app.app_context():
            engine = _db.engine
            event.listen(engine, "before_cursor_execute", _before_cursor_execute)
            try:
                yield lambda: count
            finally:
                event.remove(engine, "before_cursor_execute", _before_cursor_execute)

    return _count_queries
