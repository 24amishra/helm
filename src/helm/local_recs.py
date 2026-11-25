"""Deterministic, on-device recommendations: the floor under the cloud agent.

Every finished session with anything to say gets at least one recommendation,
even offline, with no API key, or with the spend limit hit. They're specific
(they cite this session's own numbers) but plainer than the cloud agent's;
the cloud agent can add richer ones on top.

Stored as source='observed' with a `detections` row (the deterministic detector
that fired), so they flow through the same approve/deny + feedback path.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from .agent_context import AgentContext
from .consultant import score

# kind → (title, why template, setup minutes, confidence)
TEMPLATES = {
    "download_then_file": (
        "Auto-file your downloads",
        "You downloaded a file and then moved it by hand {n}× this session ({what}). HELM can file "
        "these automatically the moment they land.", 5, 0.85),
    "copy_between_apps": (
        "Stop copying between apps by hand",
        "You copied something and switched apps {n}× this session ({what}). A direct hand-off "
        "between those apps would skip the copy-switch-paste loop.", 15, 0.7),
    "startup_routine": (
        "One click to open your work setup",
        "You opened the same set of apps/sites at the start of work {n}× ({what}). HELM can open "
        "them all at once.", 5, 0.75),
    "renavigation": (
        "Get back to {what_short} instantly",
        "You went back to {what} {n}× this session. A pinned shortcut would save the hunting.", 2, 0.6),
    "repeated_sequence": (
        "Turn a repeated routine into one step",
        "You repeated this sequence {n}× this session: {what}. That's ~{mpw:.0f} min/week; HELM can "
        "turn it into a one-click automation.", 10, 0.65),
}


FINDING_SIGNAL = {"fs_downloads_backlog": "downloads_clutter", "fs_screenshots": "desktop_screenshots",
                  "fs_installers": "leftover_installers", "fs_duplicates": "duplicate_files"}


def _technique_for(kind: str, ctx: AgentContext, library, profile):
    """The best library technique for this finding (same signal), if any."""
    if not library:
        return None
    from . import techniques as tq
    sig = {FINDING_SIGNAL.get(kind, kind)}
    roles = tq.roles_from_profile(profile.role) if profile else {"all"}
    apps = set(profile.apps) if profile else set()
    ranked = tq.retrieve(library, sig, roles, apps | {a["app"] for a in ctx.summary.get("apps", [])},
                         set((ctx.summary.get("categories") or {}).keys()), k=1)
    return ranked[0][1] if ranked else None


def generate(conn: sqlite3.Connection, ctx: AgentContext, max_recs: int = 3,
             now: Optional[float] = None, library=None, profile=None) -> list[int]:
    """Create local recs for this session's strongest patterns. Idempotent per session."""
    now = time.time() if now is None else now
    if conn.execute("SELECT 1 FROM detections WHERE session_id=? AND recipe_id LIKE 'local:%'",
                    (ctx.session_id,)).fetchone():
        return []
    from .live_recs import surfaced_signatures
    live = surfaced_signatures(conn, ctx.session_id)   # already recommended while you worked

    def _sig(p):
        if not str(p.get("ref", "")).startswith("pattern:"):
            return None
        r = conn.execute("SELECT signature FROM patterns WHERE id=?", (int(p["ref"].split(":")[1]),)).fetchone()
        return r[0] if r else None

    pats = [p for p in ctx.patterns if not live or _sig(p) not in live]
    ranked = sorted(pats, key=lambda p: -(p["est_minutes_per_week"] or 0))
    # prefer named habits over raw sequences when they tie closely
    ranked.sort(key=lambda p: (p["kind"] == "repeated_sequence", -(p["est_minutes_per_week"] or 0)))
    picks, seen_kinds = [], set()
    for p in ranked:
        if p["kind"] in TEMPLATES and (p["kind"] not in seen_kinds or p["kind"] == "repeated_sequence"):
            picks.append(p)
            seen_kinds.add(p["kind"])
        if len(picks) >= max_recs:
            break
    if not picks:
        picks = _from_summary(ctx)
    picks += _from_file_system(ctx)[:1]  # plus the single strongest file-system finding

    ids = []
    conn.execute("BEGIN")
    for p in picks:
        if "title" in p:  # prebuilt (file-system findings)
            title, why, setup, conf, what = p["title"], p["why"], p["setup"], p["conf"], p["what"]
        else:
            title_t, why_t, setup, conf = TEMPLATES.get(p["kind"], TEMPLATES["repeated_sequence"])
            what = p["what"]
            fmt = dict(n=p["times_this_session"], what=what, what_short=what.split(" (")[0],
                       mpw=p["est_minutes_per_week"] or 0)
            title, why = title_t.format(**fmt), why_t.format(**fmt)
        mpw = p["est_minutes_per_week"] or 0
        did = conn.execute(
            "INSERT INTO detections (session_id, recipe_id, confidence, minutes_per_week, evidence, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (ctx.session_id, f"local:{p['kind']}", conf, mpw, json.dumps({"ref": p["ref"], "what": what}), now)
        ).lastrowid
        tech = _technique_for(p["kind"], ctx, library, profile)
        details = {"title": title, "category": "automation", "what_it_is": title, "why_for_you": why,
                   "setup_steps": ["Review this suggestion; HELM will offer to set it up (install flow coming)."],
                   "setup_minutes": setup, "minutes_saved_per_week": round(mpw), "confidence": conf,
                   "cost": "free", "data_leaves_mac": False, "sources": [], "based_on": "observed_session",
                   "evidence": why, "evidence_refs": [p["ref"]], "session_id": ctx.session_id,
                   "generator": "local"}
        if tech is not None:  # concrete, current how-to from the library
            details.update(what_it_is=tech.summary, setup_steps=tech.steps, setup_minutes=tech.setup_minutes,
                           cost=tech.cost, data_leaves_mac=tech.data_leaves_mac, sources=tech.sources,
                           evidence_refs=[p["ref"], f"technique:{tech.id}"], technique=tech.title,
                           helm_can_set_up=bool(tech.helm_actions))
        ids.append(conn.execute(
            "INSERT INTO recommendations (source, detection_id, text, score, created_at, details)"
            " VALUES ('observed', ?, ?, ?, ?, ?)",
            (did, why, score(conf, mpw, setup), now, json.dumps(details))).lastrowid)
    conn.execute("COMMIT")
    return ids


def _from_summary(ctx: AgentContext) -> list[dict]:
    """No repeated patterns: fall back to the busiest app-switch pair, if it's notable."""
    tr = ctx.summary.get("top_transitions") or []
    if not tr:
        return []
    t = tr[0]
    back = next((x["count"] for x in tr if x["from"] == t["to"] and x["to"] == t["from"]), 0)
    n = t["count"] + back
    if n < 8:
        return []
    return [{"ref": "switches", "kind": "repeated_sequence", "times_this_session": n,
             "what": f"switching between {t['from']} and {t['to']}",
             "est_minutes_per_week": round(n * 3 / 60 * 25 / max(ctx.summary["session"]["active_minutes"] / 60, 0.25), 1)}]


def _from_file_system(ctx: AgentContext) -> list[dict]:
    """Concrete findings from the file-system audit, strongest first."""
    fs = ctx.summary.get("file_system") or {}
    out = []

    def add(root, kind, title, why, mpw, setup, conf):
        out.append({"ref": f"fs:{root}", "kind": kind, "title": title, "why": why, "what": why,
                    "est_minutes_per_week": mpw, "setup": setup, "conf": conf})

    dl = fs.get("Downloads") or {}
    if dl.get("available", True) and dl.get("files", 0) >= 80:
        old = (dl.get("age") or {}).get(">90d", 0)
        if old >= 30 or dl.get("top_level_files", 0) >= 50:
            add("Downloads", "fs_downloads_backlog", "Clear and auto-sort your Downloads",
                f"Your Downloads folder has {dl['files']} files: {dl.get('top_level_files', 0)} loose at the "
                f"top level and {old} untouched for 90+ days. HELM can file new downloads the moment they "
                f"land and move the old backlog into an archive (nothing is deleted).", 10, 10, 0.7)
    for root in ("Desktop", "Downloads"):
        r = fs.get(root) or {}
        if r.get("available", True) and r.get("screenshots", 0) >= 10:
            add(root, "fs_screenshots", "Send screenshots to their own folder",
                f"{r['screenshots']} screenshots are sitting in your {root}. HELM can route new ones into a "
                f"Screenshots folder automatically.", 5, 3, 0.75)
            break
    if (dl.get("installers") or 0) >= 5:
        add("Downloads", "fs_installers", f"Tidy up {dl['installers']} leftover installers",
            f"Your Downloads has {dl['installers']} installer files (.dmg/.pkg) left over after installing "
            f"apps. HELM can move them to an Installers folder for you to review.", 1, 2, 0.6)
    for root in ("Downloads", "Desktop", "Documents"):
        r = fs.get(root) or {}
        if r.get("available", True) and r.get("duplicate_like", 0) >= 10:
            add(root, "fs_duplicates", f"{r['duplicate_like']} likely duplicate files in {root}",
                f"{r['duplicate_like']} files in your {root} look like duplicates (same size, or names like "
                f"“file (1).pdf”), usually from downloading the same thing twice. HELM can flag them "
                f"for you to review.", 3, 5, 0.55)
            break
    out.sort(key=lambda p: -(p["est_minutes_per_week"] * p["conf"]))
    return out
