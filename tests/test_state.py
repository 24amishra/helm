import pytest
from pydantic import ValidationError

from helm import state
from helm.db import read_state
from helm.schema import AppState


def test_starts_off(conn):
    assert read_state(conn).state == "off"


def test_full_cycle_and_audit(conn):
    state.start(conn, 15, now=1000)
    assert read_state(conn).state == "watching"
    state.pause(conn, "user", now=1100)
    assert read_state(conn).pause_reason == "user"
    state.resume(conn, now=1400)
    state.stop(conn, now=1500)
    assert read_state(conn).state == "off"
    actions = [r["action"] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")]
    assert actions == ["start", "pause", "resume", "stop"]
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["end_reason"] == "stopped" and row["ended_at"] == 1500


def test_session_counts_active_seconds_only(conn):
    state.start(conn, 15, now=0)
    assert state.session_remaining(conn) == 900
    state.add_active(conn, 1, 60)
    state.pause(conn, now=100)
    assert state.session_remaining(conn) == 840   # pausing doesn't change what's left
    state.resume(conn, now=5000)
    assert state.session_remaining(conn) == 840   # nor does wall-clock time
    assert not state.session_expired(conn, now=6000)
    assert state.session_expired(conn, now=state.MAX_WALL_HOURS * 3600 + 1)


def test_orphaned_session_becomes_resumable(conn):
    state.start(conn, 15, now=0)
    state.add_active(conn, 1, 300)
    assert state.interrupt_if_orphaned(conn, now=50)
    st = read_state(conn)
    assert st.state == "paused" and st.pause_reason == "interrupted"
    state.resume(conn, auto=True, now=60)           # never auto-resumed
    assert read_state(conn).state == "paused"
    state.resume(conn, now=70)
    assert state.session_remaining(conn) == 600     # kept its 5 active minutes


def test_illegal_transitions(conn):
    with pytest.raises(state.TransitionError):
        state.pause(conn)
    with pytest.raises(state.TransitionError):
        state.resume(conn)
    state.start(conn, 15)
    with pytest.raises(state.TransitionError):
        state.start(conn, 15)


def test_auto_pause_resumes_but_user_pause_sticks(conn):
    state.start(conn, 15)
    state.pause(conn, "never_watch", blocked_by="1Password")
    assert read_state(conn).blocked_by == "1Password"
    state.resume(conn, auto=True)
    assert read_state(conn).state == "watching"

    state.pause(conn, "user")
    state.resume(conn, auto=True)          # leaving a sensitive app must not undo YOUR pause
    assert read_state(conn).state == "paused"
    state.pause(conn, "never_watch", blocked_by="x")  # auto never overrides manual
    assert read_state(conn).pause_reason == "user"


def test_manual_pause_overrides_auto_pause(conn):
    state.start(conn, 15)
    state.pause(conn, "never_watch", blocked_by="Messages")
    state.pause(conn, "hotkey")
    st = read_state(conn)
    assert st.pause_reason == "hotkey" and st.blocked_by is None
    state.resume(conn, auto=True)
    assert read_state(conn).state == "paused"


def test_invalid_states_unrepresentable():
    with pytest.raises(ValidationError):
        AppState(state="watching")  # no session
    with pytest.raises(ValidationError):
        AppState(state="paused", session_id=1)  # no reason
    with pytest.raises(ValidationError):
        AppState(state="off", session_id=3)
    with pytest.raises(ValidationError):
        AppState(state="watching", session_id=1, foo=1)  # extra=forbid
