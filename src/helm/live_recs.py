"""Recommendations while you work: don't wait for the session to end.

While HELM is watching, `check()` runs about once a minute. It re-mines the current
session's events (the same deterministic detectors as session end) and, when a habit
has clearly crossed a threshold, creates ONE recommendation right away:

    events so far ─analyze_session→ patterns ─threshold + not seen before→ rec (live:<kind>)

Rules that keep it from nagging:
  * nothing in the first few active minutes
  * at most MAX_PER_SESSION per session, at least GAP_S apart
  * a habit (pattern signature) is only ever surfaced live once, across sessions
  * habits you already automated or dismissed are skipped
  * the notification never names a site, app window or file; details stay in the window

End-of-session recs (`local_recs.generate`) skip what was already surfaced live.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from . import patterns as P
from .consultant import score
from .local_recs import TEMPLATES

FIRST_AFTER_ACTIVE_S = 180   # let HELM see a few minutes of real work first
GAP_S = 300                  # at most one live rec per 5 minutes
MAX_PER_SESSION = 2
MIN_ACTIVE_MIN_FOR_ESTIMATE = 15   # don't extrapolate "per week" from 3 minutes of data

# kind → minimum repetitions this session before it's worth interrupting you
THRESHOLDS = {"download_then_file": 2, "copy_between_apps": 4, "renavigation": 5, "repeated_sequence": 4}

# what the macOS notification says: generic on purpose (lock screens, screen sharing)
NOTIFY_TEXT = {
    "download_then_file": "You've been filing downloads by hand. HELM can do that for you.",
    "copy_between_apps": "You keep copying between the same two apps. There's a faster way.",
    "renavigation": "You keep going back to the same page. HELM can get you there in one click.",
    "repeated_sequence": "You've repeated the same routine several times. HELM can make it one step.",
}


def _live_rows(conn: sqlite3.Connection, session_id: Optional[int] = None) -> list[sqlite3.Row]:
    q = "SELECT * FROM detections WHERE recipe_id LIKE 'live:%'"
    args: tuple = ()
    if session_id is not None:
        q += " AND session_id=?"
        args = (session_id,)
    return conn.execute(q + " ORDER BY id", args).fetchall()


def surfaced_signatures(conn: sqlite3.Connection, session_id: Optional[int] = None) -> set[str]:
    out = set()
    for r in _live_rows(conn, session_id):
        try:
            sig = json.loads(r["evidence"] or "{}").get("signature")
        except ValueError:
            sig = None
        if sig:
            out.add(sig)
    return out


def _settled_signatures(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT signature FROM patterns WHERE status IN ('automated','dismissed')")}


def _qualifies(p: P.Pattern) -> bool:
    need = THRESHOLDS.get(p.kind)
    if need is None or p.occurrences < need:
        return False
    if p.kind == "repeated_sequence" and len(p.tokens) < 2:
        return False
    return True


def check(conn: sqlite3.Connection, session_id: int, now: Optional[float] = None) -> Optional[dict]:
    """Create at most one live recommendation for this session. → {rec_id, title, why, notify} or None."""
    now = time.time() if now is None else now
    row = conn.execute("SELECT active_seconds FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None or (row["active_seconds"] or 0) < FIRST_AFTER_ACTIVE_S:
        return None
    mine = _live_rows(conn, session_id)
    if len(mine) >= MAX_PER_SESSION or (mine and now - mine[-1]["created_at"] < GAP_S):
        return None
    skip = surfaced_signatures(conn) | _settled_signatures(conn)
    found = [p for p in P.analyze_session(conn, session_id) if _qualifies(p) and p.signature not in skip]
    if not found:
        return None
    active_min = max((row["active_seconds"] or 0) / 60, MIN_ACTIVE_MIN_FOR_ESTIMATE)
    # named habits beat raw sequences; then the biggest time sink
    found.sort(key=lambda p: (p.kind == "repeated_sequence", -P.minutes_per_week(p, active_min), -p.occurrences))
    p = found[0]
    mpw = P.minutes_per_week(p, active_min)
    what = p.describe()
    title_t, why_t, setup, conf = TEMPLATES[p.kind]
    fmt = dict(n=p.occurrences, what=what, what_short=what.split(" (")[0], mpw=mpw)
    title = title_t.format(**fmt)
    why = why_t.format(**fmt).replace("this session", "in the last few minutes")

    conn.execute("BEGIN")
    did = conn.execute(
        "INSERT INTO detections (session_id, recipe_id, confidence, minutes_per_week, evidence, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (session_id, f"live:{p.kind}", conf, mpw,
         json.dumps({"signature": p.signature, "what": what, "occurrences": p.occurrences}), now)).lastrowid
    details = {"title": title, "category": "automation", "what_it_is": title, "why_for_you": why,
               "setup_steps": ["Click Set it up: HELM designs it for your Mac and shows you everything first."],
               "setup_minutes": setup, "minutes_saved_per_week": round(mpw), "confidence": conf, "cost": "free",
               "data_leaves_mac": False, "sources": [], "based_on": "observed_session", "evidence": why,
               "evidence_refs": ["live"], "session_id": session_id, "generator": "live", "spotted_at": now}
    rid = conn.execute(
        "INSERT INTO recommendations (source, detection_id, text, score, created_at, details)"
        " VALUES ('observed', ?, ?, ?, ?, ?)", (did, why, score(conf, mpw, setup), now, json.dumps(details))).lastrowid
    conn.execute("COMMIT")
    return {"rec_id": rid, "title": title, "why": why, "minutes_per_week": round(mpw),
            "notify": NOTIFY_TEXT.get(p.kind, NOTIFY_TEXT["repeated_sequence"])}
