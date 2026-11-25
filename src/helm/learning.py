"""The learning loop: measure every automation, keep what helps, revert what doesn't.

    baseline (manual seconds per occurrence, from the pattern it automates)
        - your time with the automation (waiting on it + steps you still did by hand)
        = saved_seconds for that run          → running total shown in the UI

Decisions (evaluate → apply), all audited:
  revert    The automation costs time, keeps failing, or you keep doing the task
            by hand anyway → undo its setup, restore the original way, tell the user.
            Removing is the safe direction, so this is automatic; re-enable is one click.
  rollback  A v2 is doing worse than the v1 it replaced → restore v1.
  extend    After runs you keep doing the same leftover steps → *propose* a v2
            that includes them. Adding behavior always needs the user's approval.

Executing install/uninstall is the executor's job (Phase 5); this module decides.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from typing import Optional, Protocol

from .db import audit
from .patterns import humanize, tokenize

MIN_RUNS = 3                 # never judge an automation on fewer runs
WINDOW_RUNS = 10             # judge on the most recent runs
FOLLOWUP_WINDOW_S = 180      # leftover manual steps must happen this soon after a run
UNATTENDED_USER_S = 3.0      # a background run costs you ~ the click that started it
FALLBACK_DAYS = 7


class Executor(Protocol):
    def install(self, automation: sqlite3.Row) -> None: ...
    def uninstall(self, automation: sqlite3.Row) -> None: ...


class NullExecutor:
    """Until Phase 5 ships real executors: decisions are recorded, nothing is touched."""
    def install(self, automation): pass
    def uninstall(self, automation): pass


@dataclass
class Decision:
    automation_id: int
    action: str            # revert | rollback | extend
    reason: str
    tokens: tuple = ()


# ---- recording -------------------------------------------------------------

def create_automation(conn: sqlite3.Connection, *, title: str, pattern_id: Optional[int], template_id: str,
                      params: dict, undo: dict, baseline_seconds: float, recipe_id: str = "pattern",
                      parent_id: Optional[int] = None, now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    version = 1
    if parent_id is not None:
        version = conn.execute("SELECT version FROM automations WHERE id=?", (parent_id,)).fetchone()[0] + 1
    aid = conn.execute(
        "INSERT INTO automations (recipe_id, template_id, params, undo, applied_at, pattern_id, version,"
        " parent_id, status, baseline_seconds, title) VALUES (?,?,?,?,?,?,?,?, 'active', ?, ?)",
        (recipe_id, template_id, json.dumps(params), json.dumps(undo), now, pattern_id, version,
         parent_id, baseline_seconds, title)).lastrowid
    if parent_id is not None:
        conn.execute("UPDATE automations SET status='replaced', status_reason=? WHERE id=?",
                     (f"replaced by v{version} (#{aid})", parent_id))
    audit(conn, "automation_created", f"id={aid} v{version}", ts=now)
    return aid


def record_run(conn: sqlite3.Connection, automation_id: int, started: float, ended: float, *,
               trigger: str = "manual", outcome: str = "ok", attended: bool = True) -> int:
    a = conn.execute("SELECT baseline_seconds FROM automations WHERE id=?", (automation_id,)).fetchone()
    baseline = float(a["baseline_seconds"] or 0)
    took = max(0.0, ended - started)
    user = took if attended else min(took, UNATTENDED_USER_S)
    # A failed/undone run saved nothing and cost you its time (you did it by hand anyway).
    saved = (baseline - user) if outcome == "ok" else -user
    return conn.execute(
        "INSERT INTO automation_runs (automation_id, started_at, ended_at, trigger, outcome, user_seconds,"
        " baseline_seconds, saved_seconds) VALUES (?,?,?,?,?,?,?,?)",
        (automation_id, started, ended, trigger, outcome, user, baseline, saved)).lastrowid


# ---- attributing what happened around runs (needs the session's events) ----

def _pattern_tokens(conn, automation) -> tuple[str, ...]:
    if automation["pattern_id"] is None:
        return ()
    row = conn.execute("SELECT tokens FROM patterns WHERE id=?", (automation["pattern_id"],)).fetchone()
    return tuple(json.loads(row["tokens"])) if row else ()


def attribute_session(conn: sqlite3.Connection, session_id: int) -> None:
    """For each active automation: leftover manual steps after its runs, and manual
    repeats of the original task while it existed. Call while raw events still exist."""
    s = conn.execute("SELECT started_at, COALESCE(ended_at, ?) AS ended_at FROM sessions WHERE id=?",
                     (time.time(), session_id)).fetchone()
    if s is None:
        return
    rows = conn.execute("SELECT ts, kind, app, data FROM events WHERE session_id=? ORDER BY ts, id",
                        (session_id,)).fetchall()
    steps = [st for ep in tokenize(rows, dedupe=False) for st in ep]
    for a in conn.execute("SELECT * FROM automations WHERE status='active'").fetchall():
        ptoks = _pattern_tokens(conn, a)
        if not ptoks:
            continue
        pset = set(ptoks)
        runs = conn.execute("SELECT * FROM automation_runs WHERE automation_id=? AND started_at BETWEEN ? AND ?",
                            (a["id"], s["started_at"], s["ended_at"])).fetchall()
        windows = []
        for r in runs:
            end = r["ended_at"]
            windows.append((r["started_at"], end + FOLLOWUP_WINDOW_S))
            follow = [st for st in steps if end < st.ts <= end + FOLLOWUP_WINDOW_S and st.token in pset
                      and not st.token.startswith("app:")]
            fsec = (follow[-1].ts - end) if follow else 0.0
            ftoks = [st.token for st in follow]
            saved = (r["baseline_seconds"] - r["user_seconds"] - fsec) if r["outcome"] == "ok" else -r["user_seconds"]
            conn.execute("UPDATE automation_runs SET followup_seconds=?, followup_tokens=?, saved_seconds=? WHERE id=?",
                         (fsec, json.dumps(ftoks), saved, r["id"]))
        # manual repeats of the whole original sequence, outside run windows
        outside = [st.token for st in steps if st.ts >= a["applied_at"]
                   and not any(x <= st.ts <= y for x, y in windows)]
        n, i, L = 0, 0, len(ptoks)
        while i <= len(outside) - L:
            if tuple(outside[i:i + L]) == ptoks:
                n, i = n + 1, i + L
            else:
                i += 1
        if n:
            conn.execute("INSERT INTO manual_fallbacks (automation_id, session_id, occurrences) VALUES (?,?,?)"
                         " ON CONFLICT(automation_id, session_id) DO UPDATE SET occurrences=excluded.occurrences",
                         (a["id"], session_id, n))


# ---- deciding --------------------------------------------------------------

def evaluate(conn: sqlite3.Connection, now: Optional[float] = None) -> list[Decision]:
    now = time.time() if now is None else now
    out: list[Decision] = []
    for a in conn.execute("SELECT * FROM automations WHERE status='active'").fetchall():
        runs = conn.execute("SELECT * FROM automation_runs WHERE automation_id=? ORDER BY started_at DESC LIMIT ?",
                            (a["id"], WINDOW_RUNS)).fetchall()
        n = len(runs)
        bad = sum(r["outcome"] != "ok" for r in runs[:3])
        if n >= 3 and bad >= 2:
            out.append(Decision(a["id"], "revert", f"failed {bad} of its last 3 runs"))
            continue
        fallbacks = conn.execute(
            "SELECT COALESCE(SUM(f.occurrences),0) FROM manual_fallbacks f JOIN sessions s ON s.id=f.session_id"
            " WHERE f.automation_id=? AND s.started_at >= ?", (a["id"], now - FALLBACK_DAYS * 86400)).fetchone()[0]
        recent_runs = sum(r["started_at"] >= now - FALLBACK_DAYS * 86400 for r in runs)
        if fallbacks >= MIN_RUNS and fallbacks >= recent_runs:
            out.append(Decision(a["id"], "revert",
                                f"you did it by hand {fallbacks}x vs {recent_runs} automated run(s) this week"))
            continue
        if n < MIN_RUNS:
            continue
        net = sum(r["saved_seconds"] for r in runs)
        if a["parent_id"] is not None:
            parent_avg = conn.execute("SELECT AVG(saved_seconds) FROM automation_runs WHERE automation_id=?",
                                      (a["parent_id"],)).fetchone()[0]
            if parent_avg is not None and net / n < parent_avg:
                out.append(Decision(a["id"], "rollback",
                                    f"v{a['version']} saves {net / n:+.0f}s/run vs v{a['version'] - 1}'s {parent_avg:+.0f}s"))
                continue
        if net < 0:
            out.append(Decision(a["id"], "revert", f"added {-net:.0f}s over its last {n} runs instead of saving time"))
            continue
        # evolve: the same leftover steps after ≥3 of the recent OK runs
        tails = Counter(tuple(json.loads(r["followup_tokens"] or "[]")) for r in runs[:5] if r["outcome"] == "ok")
        tails.pop((), None)
        if tails:
            tail, k = tails.most_common(1)[0]
            if k >= 3:
                out.append(Decision(a["id"], "extend", f"after {k} runs you still did: "
                                    + " → ".join(humanize(t) for t in tail), tail))
    return out


def apply(conn: sqlite3.Connection, decisions: list[Decision], executor: Executor,
          now: Optional[float] = None) -> list[str]:
    """Carry out decisions. Returns plain-English notices for the UI."""
    now = time.time() if now is None else now
    notices = []
    for d in decisions:
        a = conn.execute("SELECT * FROM automations WHERE id=?", (d.automation_id,)).fetchone()
        name = a["title"] or f"automation #{a['id']}"
        if d.action == "revert":
            executor.uninstall(a)
            conn.execute("UPDATE automations SET status='reverted', status_reason=?, undone_at=? WHERE id=?",
                         (d.reason, now, a["id"]))
            audit(conn, "auto_revert", f"id={a['id']}", ts=now)
            notices.append(f"Turned off “{name}”: it {d.reason}. You're back to doing it your original way. "
                           f"Re-enable it anytime.")
        elif d.action == "rollback":
            parent = conn.execute("SELECT * FROM automations WHERE id=?", (a["parent_id"],)).fetchone()
            executor.uninstall(a)
            executor.install(parent)
            conn.execute("UPDATE automations SET status='replaced', status_reason=?, undone_at=? WHERE id=?",
                         (d.reason, now, a["id"]))
            conn.execute("UPDATE automations SET status='active', status_reason='restored after rollback' WHERE id=?",
                         (parent["id"],))
            audit(conn, "auto_rollback", f"id={a['id']} -> {parent['id']}", ts=now)
            notices.append(f"Rolled “{name}” back to v{parent['version']}: {d.reason}.")
        elif d.action == "extend":
            cur = conn.execute(
                "INSERT OR IGNORE INTO automation_proposals (automation_id, kind, tokens, description, created_at)"
                " VALUES (?, 'extend', ?, ?, ?)", (a["id"], json.dumps(d.tokens), d.reason, now))
            if cur.rowcount:
                notices.append(f"Idea for “{name}”: {d.reason}. Want a v2 that does that too?")
    return notices


def reenable(conn: sqlite3.Connection, automation_id: int, executor: Executor) -> None:
    a = conn.execute("SELECT * FROM automations WHERE id=?", (automation_id,)).fetchone()
    if a is None or a["status"] != "reverted":
        raise ValueError("only a reverted automation can be re-enabled")
    executor.install(a)
    conn.execute("UPDATE automations SET status='active', status_reason='re-enabled by you', undone_at=NULL "
                 "WHERE id=?", (automation_id,))
    # fresh start: earlier fallbacks shouldn't immediately re-trigger a revert
    conn.execute("DELETE FROM manual_fallbacks WHERE automation_id=?", (automation_id,))
    audit(conn, "reenable", f"id={automation_id}")


# ---- the running total ------------------------------------------------------

def time_saved(conn: sqlite3.Connection, since: Optional[float] = None,
               automation_id: Optional[int] = None) -> float:
    """Net seconds saved (runs that cost time count against it: an honest total)."""
    q, args = "SELECT COALESCE(SUM(saved_seconds), 0) FROM automation_runs WHERE 1=1", []
    if since is not None:
        q += " AND started_at >= ?"; args.append(since)
    if automation_id is not None:
        q += " AND automation_id = ?"; args.append(automation_id)
    return float(conn.execute(q, args).fetchone()[0])


def fmt_duration(seconds: float) -> str:
    sign = "-" if seconds < 0 else ""
    s = abs(int(round(seconds)))
    if s < 60:
        return f"{sign}{s}s"
    h, m = divmod(s // 60, 60)
    return f"{sign}{h}h {m:02d}m" if h else f"{sign}{m}m"


def after_session(conn: sqlite3.Connection, session_id: int, executor: Executor,
                  now: Optional[float] = None) -> list[str]:
    attribute_session(conn, session_id)
    return apply(conn, evaluate(conn, now=now), executor, now=now)
