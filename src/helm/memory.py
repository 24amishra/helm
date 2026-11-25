"""What HELM remembers about you, for the agent. Two layers:

1. Facts (always on, local, deterministic): your decisions (+ notes), what was
   installed, how much each automation saved, what was auto-reverted and why.
   Straight from helm.db, so they're exact.
2. A memory service (optional, `memory_backend` in config): learned, semantically
   searchable memories that persist and evolve across interactions:
     none           facts only
     mem0_local     mem0 open-source on this Mac (Claude extracts facts; local
                    embeddings + local vector store) (recommended)
     mem0_platform  mem0's hosted service (needs MEM0_API_KEY; memories leave the Mac)

Never stored in memory: raw events, titles, file names, paths, URLs, credentials.
`remember()` callers pass only abstract text (decisions, outcomes, preferences).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Optional, Protocol

from .learning import fmt_duration

log = logging.getLogger("helm")
USER_ID = "helm-user"


class Backend(Protocol):
    def search(self, query: str, limit: int) -> list[str]: ...
    def add(self, text: str, metadata: dict) -> None: ...
    def all(self) -> list[str]: ...
    def wipe(self) -> None: ...


class NoBackend:
    def search(self, query, limit): return []
    def add(self, text, metadata): pass
    def all(self): return []
    def wipe(self): pass


def facts(conn: sqlite3.Connection, limit: int = 25) -> list[str]:
    out = []
    for r in conn.execute("""SELECT r.details, f.response, f.note FROM feedback f
                             JOIN recommendations r ON r.id = f.recommendation_id
                             ORDER BY f.created_at DESC LIMIT ?""", (limit,)):
        title = json.loads(r["details"] or "{}").get("title", "a recommendation")
        out.append(f"User {r['response'].replace('_', ' ')}: “{title}”" + (f" (note: {r['note']})" if r["note"] else ""))
    for a in conn.execute("""SELECT a.title, a.status, a.status_reason, a.version,
                                    COUNT(r.id) AS runs, COALESCE(SUM(r.saved_seconds),0) AS saved
                             FROM automations a LEFT JOIN automation_runs r ON r.automation_id=a.id
                             GROUP BY a.id ORDER BY a.applied_at DESC LIMIT ?""", (limit,)):
        line = f"Automation “{a['title']}” v{a['version']} is {a['status']}: {a['runs']} runs, saved {fmt_duration(a['saved'])}"
        if a["status"] in ("reverted", "off", "replaced") and a["status_reason"]:
            line += f" (reason: {a['status_reason']})"
        out.append(line)
    return out


_backend_cache: dict = {}


def get_backend(cfg) -> Backend:
    """One backend per process (mem0 loads a model on first use)."""
    name = getattr(cfg, "memory_backend", "none")
    key = (name, str(getattr(cfg, "data_dir", "")))
    if key in _backend_cache:
        return _backend_cache[key]
    if name == "none":
        b = NoBackend()
    else:
        try:
            from .memory_mem0 import Mem0Backend
            b = Mem0Backend(cfg, hosted=(name == "mem0_platform"))
        except Exception as e:  # missing package / config / no key: degrade, don't break the agent
            log.warning("memory backend %s unavailable (%s); using facts only", name, e.__class__.__name__)
            b = NoBackend()
    _backend_cache[key] = b
    return b


def remember_async(cfg, text: str, kind: str):
    """Learning happens in the background: never blocks the UI or a command."""
    import threading
    t = threading.Thread(target=lambda: remember(get_backend(cfg), text, kind), name="helm-memory", daemon=True)
    t.start()
    return t


def recall(conn: sqlite3.Connection, backend: Backend, query: str, limit: int = 10) -> list[str]:
    """Facts + the memories most relevant to `query` (deduped, bounded)."""
    items = facts(conn, 15)
    try:
        items += backend.search(query, limit)
    except Exception as e:
        log.warning("memory search failed: %s", e)
    seen, out = set(), []
    for i in items:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out[:30]


def remember(backend: Backend, text: str, kind: str) -> None:
    try:
        backend.add(text, {"kind": kind})
    except Exception as e:
        log.warning("memory add failed: %s", e.__class__.__name__)


def decision_text(conn: sqlite3.Connection, rec_id: int, decision: str, note: Optional[str],
                  not_useful: bool) -> str:
    r = conn.execute("SELECT details FROM recommendations WHERE id=?", (rec_id,)).fetchone()
    d = json.loads(r["details"] or "{}") if r else {}
    verdict = "said was not useful" if not_useful else decision
    return (f"User {verdict} the recommendation “{d.get('title', 'unknown')}”"
            + (f" (technique: {d['technique']})" if d.get("technique") else "")
            + (f". Their note: {note}" if note else "") + ".")
