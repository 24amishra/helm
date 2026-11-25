"""Turn a session's raw events into a summary.

`summarize()` returns the cloud-safe summary the consultant may receive (after
you approve it): app names, minutes, counts, Chrome domains + page types, file
extensions. NO window titles, file names, paths, bundle ids or URLs.
`timeline()` is for the local debug view only.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Optional

CHROME = "com.google.Chrome"


def _paused_intervals(conn: sqlite3.Connection, start: float, end: float) -> list[tuple[float, float]]:
    rows = conn.execute("SELECT ts, action FROM audit_log WHERE ts BETWEEN ? AND ? AND action IN "
                        "('pause','resume','stop') ORDER BY ts, id", (start, end)).fetchall()
    out, t0 = [], None
    for r in rows:
        if r["action"] == "pause" and t0 is None:
            t0 = r["ts"]
        elif r["action"] in ("resume", "stop") and t0 is not None:
            out.append((t0, r["ts"]))
            t0 = None
    if t0 is not None:
        out.append((t0, end))
    return out


def _overlap(a: float, b: float, intervals) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in intervals)


def session_row(conn: sqlite3.Connection, session_id: Optional[int] = None):
    if session_id is None:
        return conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    return conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()


def summarize(conn: sqlite3.Connection, session_id: int, now: Optional[float] = None) -> dict:
    s = session_row(conn, session_id)
    if s is None:
        raise KeyError(f"no session {session_id}")
    end = s["ended_at"] or (time.time() if now is None else now)
    events = conn.execute("SELECT * FROM events WHERE session_id=? ORDER BY ts, id", (session_id,)).fetchall()
    paused = _paused_intervals(conn, s["started_at"], end)

    names: dict[str, str] = {}
    app_s: Counter = Counter()
    focus_n: Counter = Counter()
    transitions: Counter = Counter()
    domain_s: Counter = Counter()
    domain_visits: Counter = Counter()
    page_types: dict[str, Counter] = defaultdict(Counter)
    clip_by_app: Counter = Counter()
    copy_switch: Counter = Counter()
    files: Counter = Counter()
    tags_s: Counter = Counter()
    clicks: Counter = Counter()
    cats: dict[str, str] = {}
    idle_total = 0.0

    app = domain = tag = None
    idle = False
    pending_clip_from: Optional[str] = None
    t_prev = s["started_at"]

    def credit(t_to: float):
        nonlocal t_prev, idle_total
        span = max(0.0, t_to - t_prev) - _overlap(t_prev, t_to, paused)
        if span > 0:
            if idle:
                idle_total += span
            elif app:
                app_s[app] += span
                if app == CHROME and domain:
                    domain_s[domain] += span
                if tag:
                    tags_s[tag] += span
        t_prev = max(t_prev, t_to)

    for e in events:
        credit(e["ts"])
        d = json.loads(e["data"])
        k = e["kind"]
        if k == "app_focus":
            new = e["app"] or "?"
            names[new] = d.get("name") or new
            if d.get("category"):
                cats[new] = d["category"]
            if app and app != new:
                transitions[(app, new)] += 1
                if pending_clip_from:
                    copy_switch[(pending_clip_from, new)] += 1
                    pending_clip_from = None
            focus_n[new] += 1
            app, domain, tag = new, None, None
        elif k == "clicks":
            clicks[e["app"] or "?"] += int(d.get("count", 0))
        elif k == "window_title":
            tag = d.get("activity")
        elif k == "browser_nav":
            domain = d["domain"]
            domain_visits[domain] += 1
            page_types[domain][d["page_type"]] += 1
        elif k == "clipboard_change":
            clip_by_app[e["app"] or "?"] += 1
            pending_clip_from = e["app"] or "?"
        elif k == "idle":
            if d["state"] == "idle" and not idle:
                # the user had already been idle for idle_s; take it back from the current app
                back = min(float(d.get("idle_s", 60)), app_s.get(app, 0.0)) if app else 0.0
                if app:
                    app_s[app] -= back
                    if app == CHROME and domain:
                        domain_s[domain] = max(0.0, domain_s[domain] - back)
                idle_total += back
                idle = True
            elif d["state"] == "active":
                idle = False
        elif k == "file_event":
            op = d["op"]
            if op == "moved":
                files[f"moved {d['from_folder']}→{d['folder']}{'/subfolder' if d.get('sub') else ''} ({d['ext'] or 'no ext'})"] += 1
            else:
                files[f"{op} in {d['folder']} ({d['ext'] or 'no ext'})"] += 1

    credit(end)  # time after the last event

    m = lambda sec: round(sec / 60, 1)
    paused_s = sum(y - x for x, y in paused)
    active_s = sum(app_s.values())
    nm = lambda b: names.get(b, b)
    return {
        "session": {
            "planned_minutes": s["planned_minutes"],
            "wall_minutes": m(end - s["started_at"]),
            "active_minutes": m(active_s),
            "idle_minutes": m(idle_total),
            "paused_minutes": m(paused_s),
        },
        "apps": [{"app": nm(a), "category": cats.get(a, "other"), "active_minutes": m(sec),
                  "times_focused": focus_n[a], "clicks": clicks[a],
                  "clicks_per_minute": round(clicks[a] / (sec / 60), 1) if sec >= 30 else None}
                 for a, sec in app_s.most_common(10) if sec >= 5],
        "categories": {c: m(sum(sec for a, sec in app_s.items() if cats.get(a, "other") == c))
                       for c in sorted(set(cats.get(a, "other") for a in app_s))
                       if sum(sec for a, sec in app_s.items() if cats.get(a, "other") == c) >= 5},
        "total_clicks": sum(clicks.values()),
        "app_switches": sum(transitions.values()),
        "top_transitions": [{"from": nm(a), "to": nm(b), "count": n}
                            for (a, b), n in transitions.most_common(8)],
        "chrome": {
            "active_minutes": m(app_s.get(CHROME, 0.0)),
            "distinct_domains": len(domain_visits),
            "domains": [{"domain": dmn, "active_minutes": m(domain_s[dmn]), "visits": domain_visits[dmn],
                         "page_types": dict(page_types[dmn])}
                        for dmn in sorted(domain_visits, key=lambda x: (-domain_s[x], -domain_visits[x]))[:12]],
        },
        "clipboard": {
            "changes": sum(clip_by_app.values()),
            "by_app": {nm(a): n for a, n in clip_by_app.most_common(6)},
            "copy_then_switch": [{"copied_in": nm(a), "switched_to": nm(b), "count": n}
                                 for (a, b), n in copy_switch.most_common(6)],
        },
        "files": dict(files.most_common(12)),
        "activities": {k: m(v) for k, v in tags_s.items() if v >= 5},
    }


def timeline(conn: sqlite3.Connection, session_id: int) -> list[str]:
    """Local debug view: every stored event, human-readable."""
    out = []
    for e in conn.execute("SELECT * FROM events WHERE session_id=? ORDER BY ts, id", (session_id,)):
        d = json.loads(e["data"])
        detail = "  ".join(f"{k}={v}" for k, v in d.items())
        out.append(f"{time.strftime('%H:%M:%S', time.localtime(e['ts']))}  {e['kind']:<16} {e['app'] or '':<28} {detail}")
    return out
