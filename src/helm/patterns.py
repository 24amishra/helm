"""Pattern mining: find what you do over and over (Cofia-style), deterministically.

    events ─tokenize→ steps ─split on idle→ episodes ─mine→ repeated sequences
                                                     └─match→ known recipes

Steps are abstract and contain no titles, file names, paths or URLs, so mined
patterns can be kept after raw events are deleted (24h) and are safe to show
the automation builder (Phase 4).

Everything here is a pure function over event rows; tests in tests/test_patterns.py.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Optional

EPISODE_GAP_S = 120        # idle this long (or a pause) ends an episode
MIN_SUPPORT = 3            # a sequence must repeat this often to count
MIN_LEN, MAX_LEN = 2, 6    # sequence lengths mined
ASSUMED_ACTIVE_H_PER_WEEK = 25  # to turn "per active hour" into "per week"; shown as an estimate


@dataclass(frozen=True)
class Step:
    ts: float
    token: str


@dataclass
class Pattern:
    tokens: tuple[str, ...]
    occurrences: int
    avg_seconds: float
    kind: str = "repeated_sequence"   # or a known recipe id
    meta: dict = field(default_factory=dict)

    @property
    def signature(self) -> str:
        return hashlib.sha1(("|".join(self.tokens) + "#" + self.kind).encode()).hexdigest()[:16]

    def describe(self) -> str:
        return " → ".join(humanize(t) for t in self.tokens)


# ---- tokenizing ------------------------------------------------------------

def tokenize(rows: Iterable, dedupe: bool = True) -> list[list[Step]]:
    """Event rows (sqlite Row or dict with ts/kind/app/data) → episodes of steps.
    dedupe merges immediate repeats (good for mining; off when counting actions)."""
    episodes: list[list[Step]] = [[]]
    names: dict[str, str] = {}
    cur_app: Optional[str] = None
    last_ts: Optional[float] = None

    def push(ts: float, tok: str):
        ep = episodes[-1]
        if not dedupe or not ep or ep[-1].token != tok:
            ep.append(Step(ts, tok))

    for r in rows:
        ts, kind, app = r["ts"], r["kind"], r["app"]
        d = json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
        if last_ts is not None and ts - last_ts > EPISODE_GAP_S * 5 and episodes[-1]:
            episodes.append([])  # long silent gap (pause/stop) also splits
        last_ts = ts
        if kind == "idle":
            if d.get("state") == "idle" and episodes[-1]:
                episodes.append([])
            continue
        if kind == "app_focus":
            cur_app = app
            names[app or "?"] = d.get("name") or app or "?"
            push(ts, f"app:{names[app or '?']}")
        elif kind == "browser_nav":
            push(ts, f"web:{d['domain']}:{d['page_type']}")
        elif kind == "window_title" and d.get("activity"):
            push(ts, f"activity:{d['activity']}")
        elif kind == "clipboard_change":
            push(ts, f"copy@{names.get(app or '?', app or '?')}")
        elif kind == "file_event":
            sub = "/sub" if d.get("sub") else ""
            if d["op"] == "moved":
                fsub = "/sub" if d.get("from_sub") else ""
                push(ts, f"file:moved:{d['from_folder']}{fsub}>{d['folder']}{sub}:{d.get('ext') or '-'}")
            else:
                push(ts, f"file:{d['op']}:{d['folder']}{sub}:{d.get('ext') or '-'}")
    return [e for e in episodes if e]


def humanize(tok: str) -> str:
    kind, _, rest = tok.partition(":")
    if tok.startswith("copy@"):
        return f"copy in {tok[5:]}"
    if kind == "app":
        return f"switch to {rest}"
    if kind == "web":
        dom, _, typ = rest.partition(":")
        return f"{dom} ({typ})"
    if kind == "activity":
        return rest.replace("_", " ")
    if kind == "file":
        op, _, rest2 = rest.partition(":")
        where, _, ext = rest2.rpartition(":")
        where = where.replace("/sub", "/subfolder").replace(">", " → ")
        return f"{op} {ext} file ({where})"
    return tok


# ---- mining repeated sequences --------------------------------------------

def _is_trivial(seq: tuple[str, ...]) -> bool:
    # bouncing between two apps with nothing else is captured by the ping-pong recipe
    return all(t.startswith("app:") for t in seq) and len(set(seq)) <= 2


def mine(episodes: list[list[Step]], min_support: int = MIN_SUPPORT) -> list[Pattern]:
    """Contiguous sequences repeated ≥ min_support times (non-overlapping), maximal only."""
    occ: dict[tuple, list[float]] = defaultdict(list)
    for ep in episodes:
        toks = [s.token for s in ep]
        for n in range(MIN_LEN, MAX_LEN + 1):
            last_end: dict[tuple, int] = {}
            for i in range(len(toks) - n + 1):
                seq = tuple(toks[i:i + n])
                if len(set(seq)) < 2 or _is_trivial(seq):
                    continue
                if i < last_end.get(seq, -1):
                    continue  # overlapping occurrence
                last_end[seq] = i + n
                occ[seq].append(ep[i + n - 1].ts - ep[i].ts)
    found = {seq: d for seq, d in occ.items() if len(d) >= min_support}
    # keep maximal: drop a sequence if a longer one containing it repeats as often
    out = []
    for seq, durs in found.items():
        if any(len(o) > len(seq) and len(od) >= len(durs) and _contains(o, seq) for o, od in found.items()):
            continue
        out.append(Pattern(seq, len(durs), sum(durs) / len(durs)))
    return _collapse_loops(out)


def _collapse_loops(pats: list[Pattern]) -> list[Pattern]:
    """A habit done in a loop (A→B→C→A→B→C) is mined once per starting point.
    Keep one: drop p if a kept, at-least-as-long q contains p within its doubled
    cycle (q+q) and repeats about as often."""
    kept: list[Pattern] = []
    for p in sorted(pats, key=lambda x: (-len(x.tokens), -x.occurrences, -x.avg_seconds)):
        if any(_contains(q.tokens + q.tokens, p.tokens) and q.occurrences >= p.occurrences - 1
               for q in kept):
            continue
        kept.append(p)
    kept.sort(key=lambda x: (-x.occurrences * len(x.tokens), -x.avg_seconds))
    return kept


def _contains(big: tuple, small: tuple) -> bool:
    n = len(small)
    return any(big[i:i + n] == small for i in range(len(big) - n + 1))


# ---- known recipes (fire on fewer repetitions: we already know they're slow) ----

def known_recipes(episodes: list[list[Step]]) -> list[Pattern]:
    steps = [s for ep in episodes for s in ep]
    out: list[Pattern] = []

    # 1. download, then drag into a folder by hand (within 10 min)
    pending: dict[str, float] = {}
    moves: list[tuple[str, float]] = []
    for s in steps:
        if s.token.startswith(("file:downloaded:Downloads", "file:created:Downloads")):
            pending[s.token.rsplit(":", 1)[-1]] = s.ts
        elif s.token.startswith("file:moved:Downloads"):
            ext = s.token.rsplit(":", 1)[-1]
            if ext in pending and s.ts - pending[ext] <= 600:
                moves.append((s.token, s.ts - pending.pop(ext)))
    if moves:
        dest = Counter(t for t, _ in moves).most_common(1)[0][0]
        out.append(Pattern((dest,), len(moves), sum(d for _, d in moves) / len(moves),
                           kind="download_then_file", meta={"destinations": dict(Counter(t for t, _ in moves))}))

    # 2. copy in A → switch to B, repeatedly (moving data by hand)
    pairs: Counter = Counter()
    durs: dict[tuple, list[float]] = defaultdict(list)
    for ep in episodes:
        for i, s in enumerate(ep):
            if s.token.startswith("copy@"):
                nxt = next((x for x in ep[i + 1:i + 4] if x.token.startswith("app:")), None)
                if nxt and nxt.token[4:] != s.token[5:]:
                    key = (s.token[5:], nxt.token[4:])
                    pairs[key] += 1
                    durs[key].append(nxt.ts - s.ts)
    for (a, b), n in pairs.items():
        if n >= 3:
            out.append(Pattern((f"copy@{a}", f"app:{b}"), n, sum(durs[(a, b)]) / n,
                               kind="copy_between_apps", meta={"from": a, "to": b}))

    # 3. startup routine: the same opening apps/sites across ≥2 episodes
    openings: Counter = Counter()
    for ep in episodes:
        head = [s for s in ep if s.ts - ep[0].ts <= 300 and s.token.startswith(("app:", "web:"))]
        sig = tuple(sorted(set(t.token for t in head)))
        if len(sig) >= 3:
            openings[sig] += 1
    for sig, n in openings.items():
        if n >= 2:
            out.append(Pattern(sig, n, 300.0, kind="startup_routine"))

    # 4. re-navigating to the same page type ≥3 times with other things between
    # (search pages are different queries each time: not a "same place" habit)
    visits: Counter = Counter(s.token for s in steps if s.token.startswith("web:")
                              and not s.token.endswith((":search", ":ai-search")))
    for tok, n in visits.items():
        if n >= 4:
            out.append(Pattern((tok,), n, 20.0, kind="renavigation"))
    return out


# ---- estimates + persistence ----------------------------------------------

def minutes_per_week(p: Pattern, active_minutes: float) -> float:
    if active_minutes <= 0:
        return 0.0
    per_hour = p.occurrences / (active_minutes / 60)
    return round(per_hour * ASSUMED_ACTIVE_H_PER_WEEK * p.avg_seconds / 60, 1)


def analyze_session(conn: sqlite3.Connection, session_id: int) -> list[Pattern]:
    rows = conn.execute("SELECT ts, kind, app, data FROM events WHERE session_id=? ORDER BY ts, id",
                        (session_id,)).fetchall()
    eps = tokenize(rows)
    return known_recipes(eps) + mine(eps)


def save_patterns(conn: sqlite3.Connection, session_id: int, found: list[Pattern],
                  active_minutes: float, now: Optional[float] = None) -> int:
    """Upsert patterns (abstract, persistent) + per-session sightings. Idempotent per session."""
    now = time.time() if now is None else now
    conn.execute("BEGIN")
    for p in found:
        conn.execute(
            "INSERT INTO patterns (signature, kind, tokens, description, meta, first_seen, last_seen, status)"
            " VALUES (?,?,?,?,?,?,?, 'new') ON CONFLICT(signature) DO UPDATE SET last_seen=excluded.last_seen,"
            " meta=excluded.meta",
            (p.signature, p.kind, json.dumps(p.tokens), p.describe(), json.dumps(p.meta), now, now))
        pid = conn.execute("SELECT id FROM patterns WHERE signature=?", (p.signature,)).fetchone()[0]
        conn.execute(
            "INSERT INTO pattern_sightings (pattern_id, session_id, occurrences, avg_seconds, minutes_per_week)"
            " VALUES (?,?,?,?,?) ON CONFLICT(pattern_id, session_id) DO UPDATE SET"
            " occurrences=excluded.occurrences, avg_seconds=excluded.avg_seconds,"
            " minutes_per_week=excluded.minutes_per_week",
            (pid, session_id, p.occurrences, p.avg_seconds, minutes_per_week(p, active_minutes)))
    conn.execute("COMMIT")
    return len(found)


def list_patterns(conn: sqlite3.Connection, include_done: bool = False) -> list[sqlite3.Row]:
    where = "" if include_done else "WHERE p.status IN ('new','offered')"
    return conn.execute(f"""
        SELECT p.*, SUM(s.occurrences) AS total_occurrences, COUNT(s.session_id) AS sessions,
               AVG(s.minutes_per_week) AS est_minutes_per_week
        FROM patterns p JOIN pattern_sightings s ON s.pattern_id = p.id {where}
        GROUP BY p.id ORDER BY est_minutes_per_week DESC""").fetchall()
