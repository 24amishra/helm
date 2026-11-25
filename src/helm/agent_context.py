"""What the agent sees: one bounded, versioned, testable context per session.

    session_analyses (frozen at session end)  ┐
    patterns (+ sightings)                    ├─► AgentContext ─► payload (YAML) ─► cloud agent
    profile (role, apps, goals)               ┘                └─► ref ids the agent must cite

Every item the agent may base a recommendation on has a stable ref id
(`pattern:12`, `app:Code`, `domain:github.com`, `clipboard`, `files`). The agent
must cite refs in `evidence_refs`; recommendations citing nothing that exists are
rejected (hallucination guard). Raw events, titles, file names and URLs never
appear here.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Optional

from .profile import Profile
from .summary import summarize

CONTEXT_VERSION = 1
MAX_PATTERNS = 15
MAX_DOMAINS = 12


@dataclass
class AgentContext:
    session_id: int
    summary: dict
    patterns: list[dict]
    refs: set[str] = field(default_factory=set)

    def as_payload_section(self) -> dict:
        return {"context_version": CONTEXT_VERSION, "observed_session": self.summary,
                "observed_patterns": self.patterns, "valid_evidence_refs": sorted(self.refs)}


def snapshot_session(conn: sqlite3.Connection, session_id: int, pattern_ids: list[int],
                     now: Optional[float] = None, share_folder_names: bool = False) -> dict:
    """Freeze the cloud-safe summary (+ file-system view) at session end (idempotent)."""
    from . import fs_audit
    summ = summarize(conn, session_id)
    fa = fs_audit.load(conn, session_id)
    if fa:
        summ["file_system"] = fs_audit.cloud_view(fa, share_folder_names)
    conn.execute(
        "INSERT INTO session_analyses (session_id, created_at, summary, pattern_ids) VALUES (?,?,?,?)"
        " ON CONFLICT(session_id) DO UPDATE SET summary=excluded.summary, pattern_ids=excluded.pattern_ids",
        (session_id, time.time() if now is None else now, json.dumps(summ), json.dumps(pattern_ids)))
    return summ


def build(conn: sqlite3.Connection, session_id: int) -> AgentContext:
    row = conn.execute("SELECT * FROM session_analyses WHERE session_id=?", (session_id,)).fetchone()
    if row is not None:
        summ, pids = json.loads(row["summary"]), json.loads(row["pattern_ids"])
    else:  # not snapshotted yet (e.g. old session): compute from raw events if they still exist
        from . import fs_audit
        summ = summarize(conn, session_id)
        fa = fs_audit.load(conn, session_id)
        if fa:
            summ["file_system"] = fs_audit.cloud_view(fa)
        pids = [r[0] for r in conn.execute(
            "SELECT pattern_id FROM pattern_sightings WHERE session_id=?", (session_id,))]
    summ = dict(summ)
    summ["chrome"] = dict(summ.get("chrome", {}))
    summ["chrome"]["domains"] = summ["chrome"].get("domains", [])[:MAX_DOMAINS]

    pats = []
    if pids:
        q = ",".join("?" * len(pids))
        for r in conn.execute(f"""
                SELECT p.id, p.kind, p.description, s.occurrences, s.avg_seconds, s.minutes_per_week
                FROM patterns p JOIN pattern_sightings s ON s.pattern_id=p.id AND s.session_id=?
                WHERE p.id IN ({q}) ORDER BY s.minutes_per_week DESC LIMIT ?""",
                (session_id, *pids, MAX_PATTERNS)):
            pats.append({"ref": f"pattern:{r['id']}", "kind": r["kind"], "what": r["description"],
                         "times_this_session": r["occurrences"],
                         "seconds_each": round(r["avg_seconds"]), "est_minutes_per_week": r["minutes_per_week"]})

    refs = {p["ref"] for p in pats}
    refs |= {f"app:{a['app']}" for a in summ.get("apps", [])}
    refs |= {f"domain:{d['domain']}" for d in summ["chrome"]["domains"]}
    if summ.get("clipboard", {}).get("changes"):
        refs.add("clipboard")
    if summ.get("files"):
        refs.add("files")
    if summ.get("top_transitions"):
        refs.add("switches")
    if summ.get("total_clicks"):
        refs.add("clicks")
    refs |= {f"fs:{root}" for root, v in (summ.get("file_system") or {}).items() if v.get("available", True)}
    return AgentContext(session_id, summ, pats, refs)


def payload(profile: Profile, already_decided: list[str], ctx: Optional[AgentContext]) -> dict:
    body = {"client_profile": profile.model_dump(), "already_decided": already_decided}
    if ctx is not None:
        body.update(ctx.as_payload_section())
    return body


def valid_refs(cited: list[str], ctx: AgentContext) -> list[str]:
    return [r for r in cited if r in ctx.refs]
