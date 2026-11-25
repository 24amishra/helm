"""The watching / paused / off state machine.

Every transition re-validates the whole AppState (illegal states can't be built),
writes it and an audit row in one transaction, and is shared by the menu-bar app,
the hotkey, and the CLI through the DB. There's no in-memory source of truth to drift.

Transitions:
    off      --start-->        watching
    watching --pause-->        paused (user|hotkey)
    watching --auto_pause-->   paused (never_watch)
    paused   --resume-->       watching      (any pause reason)
    paused(never_watch) --auto_resume--> watching   (user pauses are never auto-resumed)
    paused(never_watch) --pause-->  paused(user)    (your pause wins and sticks)
    watching|paused --stop--> off
"""
from __future__ import annotations

import sqlite3
import time
from typing import Optional

from .db import audit, read_state, write_state
from .schema import AppState, PauseReason


MAX_WALL_HOURS = 12  # a session that's never finished closes after this


class TransitionError(ValueError):
    pass


def _commit(conn: sqlite3.Connection, new: AppState, action: str, detail: str | None = None,
            now: float | None = None) -> AppState:
    write_state(conn, new)
    audit(conn, action, detail, ts=now)
    return new


def _tx(conn: sqlite3.Connection):
    # BEGIN IMMEDIATE takes the write lock up front: read-modify-write is atomic
    # across processes (menu app vs CLI).
    conn.execute("BEGIN IMMEDIATE")


def start(conn: sqlite3.Connection, minutes: int, now: Optional[float] = None) -> AppState:
    now = time.time() if now is None else now
    _tx(conn)
    try:
        cur = read_state(conn)
        if cur.state != "off":
            raise TransitionError(f"already {cur.state}; stop the current session first")
        sid = conn.execute(
            "INSERT INTO sessions (started_at, planned_minutes, ends_at, target_active_seconds)"
            " VALUES (?, ?, ?, ?)",
            (now, minutes, now + MAX_WALL_HOURS * 3600, minutes * 60.0),
        ).lastrowid
        new = _commit(conn, AppState(state="watching", session_id=sid), "start", f"session={sid} minutes={minutes}", now=now)
        conn.execute("COMMIT")
        return new
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def pause(conn: sqlite3.Connection, reason: PauseReason = "user", blocked_by: str | None = None,
          now: Optional[float] = None) -> AppState:
    now = time.time() if now is None else now
    _tx(conn)
    try:
        cur = read_state(conn)
        if cur.state == "off":
            raise TransitionError("nothing to pause; Helm is off")
        if cur.state == "paused":
            # A manual pause overrides an auto-pause (so leaving the sensitive app
            # won't resume it). Auto-pause never overrides a manual one.
            if reason != "never_watch" and cur.pause_reason == "never_watch":
                new = cur.model_copy(update={"pause_reason": reason, "blocked_by": None})
                new = _commit(conn, AppState.model_validate(new.model_dump()), "pause", reason, now=now)
            elif reason == "never_watch" and cur.pause_reason == "never_watch" and blocked_by != cur.blocked_by:
                # still auto-paused, but for a different reason: keep the menu label truthful
                new = cur.model_copy(update={"blocked_by": blocked_by})
                write_state(conn, AppState.model_validate(new.model_dump()))
            else:
                new = cur
            conn.execute("COMMIT")
            return new
        new = AppState(state="paused", session_id=cur.session_id, pause_reason=reason,
                       paused_at=now, blocked_by=blocked_by if reason == "never_watch" else None)
        # Don't put blocked_by (could be an app name) in the audit detail.
        _commit(conn, new, "pause", reason, now=now)
        conn.execute("COMMIT")
        return new
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def resume(conn: sqlite3.Connection, auto: bool = False, now: Optional[float] = None) -> AppState:
    """Resume watching. ``auto=True`` (leaving a never-watch app) only lifts auto-pauses."""
    now = time.time() if now is None else now
    _tx(conn)
    try:
        cur = read_state(conn)
        if cur.state != "paused":
            if auto:
                conn.execute("COMMIT")
                return cur
            raise TransitionError(f"nothing to resume; Helm is {cur.state}")
        if auto and cur.pause_reason != "never_watch":
            conn.execute("COMMIT")
            return cur
        new = _commit(conn, AppState(state="watching", session_id=cur.session_id),
                      "resume", "auto" if auto else "user", now=now)
        conn.execute("COMMIT")
        return new
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def stop(conn: sqlite3.Connection, reason: str = "stopped", now: Optional[float] = None) -> AppState:
    now = time.time() if now is None else now
    _tx(conn)
    try:
        cur = read_state(conn)
        if cur.state == "off":
            conn.execute("COMMIT")
            return cur
        conn.execute("UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                     (now, reason, cur.session_id))
        new = _commit(conn, AppState(), "stop", reason, now=now)
        conn.execute("COMMIT")
        return new
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def session_remaining(conn: sqlite3.Connection, now: Optional[float] = None) -> Optional[float]:
    """*Active* seconds still needed (idle, paused, asleep and locked time don't count)."""
    st = read_state(conn)
    if st.state == "off":
        return None
    row = conn.execute("SELECT active_seconds, target_active_seconds FROM sessions WHERE id = ?",
                       (st.session_id,)).fetchone()
    if row is None:
        return None
    return max(0.0, (row["target_active_seconds"] or 0) - row["active_seconds"])


def session_expired(conn: sqlite3.Connection, now: Optional[float] = None) -> bool:
    """Safety valve: a session left open for MAX_WALL_HOURS ends even if never finished."""
    now = time.time() if now is None else now
    st = read_state(conn)
    if st.state == "off":
        return False
    row = conn.execute("SELECT ends_at FROM sessions WHERE id = ?", (st.session_id,)).fetchone()
    return row is not None and now >= row["ends_at"]


def add_active(conn: sqlite3.Connection, session_id: int, seconds: float) -> None:
    conn.execute("UPDATE sessions SET active_seconds = active_seconds + ? WHERE id = ?",
                 (max(0.0, seconds), session_id))


def interrupt_if_orphaned(conn: sqlite3.Connection, now: Optional[float] = None) -> bool:
    """On startup with nobody capturing: a 'watching' session is a lie. Pause it as
    interrupted so its active minutes are kept and the user can resume."""
    st = read_state(conn)
    if st.state == "watching" or (st.state == "paused" and st.pause_reason == "never_watch"):
        if st.state == "paused":  # convert auto-pause into a sticky one
            resume(conn, auto=True, now=now)
        pause(conn, "interrupted", now=now)
        return True
    return False
