import pytest
from pydantic import ValidationError

from helm import state
from helm.db import record_event
from helm.schema import Event


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def test_events_only_recorded_while_watching(conn):
    e = Event(kind="app_focus", app="com.google.Chrome")
    assert record_event(conn, e) is False          # off
    state.start(conn, 15)
    assert record_event(conn, e) is True           # watching
    state.pause(conn)
    assert record_event(conn, e) is False          # paused
    state.resume(conn)
    state.stop(conn)
    assert record_event(conn, e) is False          # off again
    assert count(conn) == 1
    sid = conn.execute("SELECT session_id FROM events").fetchone()[0]
    assert sid == 1


def test_event_contract_rejects_content():
    with pytest.raises(ValidationError):
        Event(kind="clipboard_change", content="secret")    # extra field
    with pytest.raises(ValidationError):
        Event(kind="window_title", data={"title": "x" * 301})  # too long
    with pytest.raises(ValidationError):
        Event(kind="keystroke")                             # not a capturable kind
