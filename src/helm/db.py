"""SQLite store: one file, ``data/helm.db``.

Connections are short-lived (open → work → close). That matters for
``Stop & delete everything``: no long-held handle keeps writing into a deleted file.

Schema migrations are a list; ``PRAGMA user_version`` records how many have run.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .schema import AppState, Event

DATA_MARKER = ".helm-data"  # purge refuses to wipe a folder without this

MIGRATIONS: list[str] = [
    # v1: Phase 1 schema. Later phases fill these tables.
    """
    CREATE TABLE app_state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE sessions (
        id              INTEGER PRIMARY KEY,
        started_at      REAL NOT NULL,
        planned_minutes INTEGER NOT NULL,
        ends_at         REAL NOT NULL,     -- pushed later by time spent paused
        ended_at        REAL,
        end_reason      TEXT               -- completed | stopped | purged | app_restart
    );
    -- Raw metadata events. Deleted after retention_hours (default 24).
    CREATE TABLE events (
        id         INTEGER PRIMARY KEY,
        session_id INTEGER REFERENCES sessions(id),
        ts         REAL NOT NULL,
        kind       TEXT NOT NULL,
        app        TEXT,
        data       TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX events_ts ON events(ts);
    CREATE INDEX events_session ON events(session_id, ts);
    -- Detected patterns: persist after raw events are pruned.
    CREATE TABLE detections (
        id                INTEGER PRIMARY KEY,
        session_id        INTEGER REFERENCES sessions(id),
        recipe_id         TEXT NOT NULL,
        confidence        REAL NOT NULL,
        minutes_per_week  REAL NOT NULL,
        evidence          TEXT NOT NULL,   -- JSON summary, no raw events
        created_at        REAL NOT NULL
    );
    -- Every recommendation, whatever its source, ends in an explicit approve/deny.
    --   observed   = a detector fired on your activity (detection_id set)
    --   consultant = matched from your stated work profile against the playbook
    --                catalog of current workflow/AI automations (play_id set)
    CREATE TABLE recommendations (
        id            INTEGER PRIMARY KEY,
        source        TEXT NOT NULL CHECK (source IN ('observed', 'consultant')),
        detection_id  INTEGER REFERENCES detections(id),
        play_id       TEXT,
        text          TEXT NOT NULL,
        score         REAL NOT NULL,
        created_at    REAL NOT NULL,
        shown_at      REAL,
        decided_at    REAL,
        status        TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'shown', 'approved', 'denied', 'snoozed')),
        CHECK ((source = 'observed') = (detection_id IS NOT NULL)),
        CHECK ((source = 'consultant') = (play_id IS NOT NULL))
    );
    -- "My automations": everything Helm applied, with what's needed to undo it.
    CREATE TABLE automations (
        id           INTEGER PRIMARY KEY,
        recipe_id    TEXT NOT NULL,
        template_id  TEXT NOT NULL,
        params       TEXT NOT NULL,
        undo         TEXT NOT NULL,
        applied_at   REAL NOT NULL,
        undone_at    REAL
    );
    CREATE TABLE feedback (
        id                 INTEGER PRIMARY KEY,
        recommendation_id  INTEGER REFERENCES recommendations(id),
        response           TEXT NOT NULL,  -- approved|denied|not_useful (+ optional note)
        note               TEXT,
        created_at         REAL NOT NULL
    );
    -- Every state change / apply / undo / prune. Actions only, never activity data.
    CREATE TABLE audit_log (
        id      INTEGER PRIMARY KEY,
        ts      REAL NOT NULL,
        action  TEXT NOT NULL,
        detail  TEXT
    );
    """,
    # v2: consultant mode (cloud recommendations from the user-written profile).
    """
    ALTER TABLE recommendations ADD COLUMN details TEXT;   -- JSON: title, steps, sources...
    -- Exactly what was sent to the cloud model, for transparency.
    CREATE TABLE consult_runs (
        id             INTEGER PRIMARY KEY,
        ts             REAL NOT NULL,
        model          TEXT NOT NULL,
        payload        TEXT NOT NULL,
        status         TEXT NOT NULL,        -- ok | error
        n_recs         INTEGER NOT NULL DEFAULT 0,
        input_tokens   INTEGER,
        output_tokens  INTEGER,
        error          TEXT
    );
    """,
    # v3: mined patterns (abstract steps only; persist after raw events are pruned).
    """
    CREATE TABLE patterns (
        id           INTEGER PRIMARY KEY,
        signature    TEXT NOT NULL UNIQUE,
        kind         TEXT NOT NULL,          -- repeated_sequence | known recipe id
        tokens       TEXT NOT NULL,          -- JSON list of abstract steps
        description  TEXT NOT NULL,
        meta         TEXT NOT NULL DEFAULT '{}',
        first_seen   REAL NOT NULL,
        last_seen    REAL NOT NULL,
        status       TEXT NOT NULL DEFAULT 'new'
                     CHECK (status IN ('new', 'offered', 'automated', 'dismissed'))
    );
    CREATE TABLE pattern_sightings (
        pattern_id        INTEGER NOT NULL REFERENCES patterns(id),
        session_id        INTEGER NOT NULL REFERENCES sessions(id),
        occurrences       INTEGER NOT NULL,
        avg_seconds       REAL NOT NULL,
        minutes_per_week  REAL NOT NULL,
        PRIMARY KEY (pattern_id, session_id)
    );
    """,
    # v4: learning loop: every automation is measured against the manual baseline.
    """
    ALTER TABLE automations ADD COLUMN pattern_id INTEGER REFERENCES patterns(id);
    ALTER TABLE automations ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE automations ADD COLUMN parent_id INTEGER REFERENCES automations(id);
    ALTER TABLE automations ADD COLUMN status TEXT NOT NULL DEFAULT 'active';  -- active|reverted|replaced|off
    ALTER TABLE automations ADD COLUMN baseline_seconds REAL;   -- manual time per occurrence
    ALTER TABLE automations ADD COLUMN status_reason TEXT;
    ALTER TABLE automations ADD COLUMN title TEXT;
    -- One row per run. saved_seconds = baseline - your time with the automation.
    CREATE TABLE automation_runs (
        id                INTEGER PRIMARY KEY,
        automation_id     INTEGER NOT NULL REFERENCES automations(id),
        started_at        REAL NOT NULL,
        ended_at          REAL NOT NULL,
        trigger           TEXT NOT NULL,          -- manual|hotkey|file|schedule
        outcome           TEXT NOT NULL CHECK (outcome IN ('ok', 'failed', 'undone')),
        user_seconds      REAL NOT NULL,          -- time you spent/waited on it
        followup_seconds  REAL NOT NULL DEFAULT 0,-- leftover manual steps right after
        followup_tokens   TEXT,                   -- JSON abstract steps you still did
        baseline_seconds  REAL NOT NULL,
        saved_seconds     REAL NOT NULL
    );
    CREATE INDEX runs_auto ON automation_runs(automation_id, started_at);
    -- You did the original task by hand while the automation existed.
    CREATE TABLE manual_fallbacks (
        id             INTEGER PRIMARY KEY,
        automation_id  INTEGER NOT NULL REFERENCES automations(id),
        session_id     INTEGER NOT NULL,
        occurrences    INTEGER NOT NULL,
        UNIQUE (automation_id, session_id)
    );
    -- Helm's proposals to change an automation (extend → needs approval).
    CREATE TABLE automation_proposals (
        id             INTEGER PRIMARY KEY,
        automation_id  INTEGER NOT NULL REFERENCES automations(id),
        kind           TEXT NOT NULL CHECK (kind IN ('extend')),
        tokens         TEXT NOT NULL,
        description    TEXT NOT NULL,
        created_at     REAL NOT NULL,
        status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','denied')),
        UNIQUE (automation_id, kind, tokens)
    );
    """,
    # v5: sessions measure *active* time (not idle, not paused, not asleep/locked).
    """
    ALTER TABLE sessions ADD COLUMN active_seconds REAL NOT NULL DEFAULT 0;
    ALTER TABLE sessions ADD COLUMN target_active_seconds REAL;
    ALTER TABLE sessions ADD COLUMN probe_errors TEXT;   -- JSON counts per probe, for diagnostics
    """,
    # v6: the agent's input, frozen at session end. Survives raw-event pruning, so a
    # failed consult (offline, spend limit) can be retried days later.
    """
    CREATE TABLE session_analyses (
        session_id   INTEGER PRIMARY KEY REFERENCES sessions(id),
        created_at   REAL NOT NULL,
        summary      TEXT NOT NULL,     -- summary.summarize() JSON (cloud-safe)
        pattern_ids  TEXT NOT NULL      -- JSON list of patterns.id seen this session
    );
    """,
    # v7: file-system audit per session (counts + local folder names; no file names).
    """
    CREATE TABLE fs_audits (
        session_id  INTEGER PRIMARY KEY REFERENCES sessions(id),
        created_at  REAL NOT NULL,
        audit       TEXT NOT NULL
    );
    """,
    # v8: every file an automation moved (local paths: needed to move them back).
    """
    CREATE TABLE automation_moves (
        id             INTEGER PRIMARY KEY,
        automation_id  INTEGER NOT NULL REFERENCES automations(id),
        run_id         INTEGER REFERENCES automation_runs(id),   -- NULL = install-time tidy-up
        ts             REAL NOT NULL,
        src            TEXT NOT NULL,                            -- '' = folder HELM created
        dst            TEXT NOT NULL,
        undone_at      REAL
    );
    CREATE INDEX moves_auto ON automation_moves(automation_id);
    """,
    # v9: every script run (sandboxed model-written code): output + file snapshot for one-click undo.
    """
    CREATE TABLE script_runs (
        id             INTEGER PRIMARY KEY,
        automation_id  INTEGER NOT NULL REFERENCES automations(id),
        step_index     INTEGER NOT NULL,
        run_id         INTEGER REFERENCES automation_runs(id),
        started_at     REAL NOT NULL,
        ended_at       REAL,
        exit_code      INTEGER,
        output         TEXT,                -- tail, local only
        snapshot_dir   TEXT,
        changes        TEXT,                -- JSON {created, modified, deleted}
        undone_at      REAL
    );
    CREATE INDEX script_runs_auto ON script_runs(automation_id);
    """,
    # v10: things everyday actions created in your apps (reminders, notes, calendar events), for undo.
    """
    CREATE TABLE automation_items (
        id             INTEGER PRIMARY KEY,
        automation_id  INTEGER NOT NULL REFERENCES automations(id),
        kind           TEXT NOT NULL,       -- reminder | note | calendar_event
        ref            TEXT NOT NULL,       -- the app's own id for it (local only)
        extra          TEXT,                -- JSON, e.g. {"calendar": "Work"}
        label          TEXT,
        created_at     REAL NOT NULL,
        removed_at     REAL
    );
    CREATE INDEX automation_items_auto ON automation_items(automation_id);
    """,
]


def _migrate(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] >= len(MIGRATIONS):
        return
    # Menu app and CLI may open a fresh DB at the same moment: take the write
    # lock, then re-check the version inside it.
    conn.execute("BEGIN IMMEDIATE")
    try:
        (version,) = conn.execute("PRAGMA user_version").fetchone()
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            for stmt in (s.strip() for s in sql.split(";")):
                if stmt:
                    conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {i}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


@contextmanager
def connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    (db_path.parent / DATA_MARKER).touch(exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5, isolation_level=None)  # autocommit; explicit BEGIN
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        _migrate(conn)
        yield conn
    finally:
        conn.close()


def audit(conn: sqlite3.Connection, action: str, detail: str | None = None,
          ts: float | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (ts, action, detail) VALUES (?, ?, ?)",
        (time.time() if ts is None else ts, action, detail),
    )


def read_state(conn: sqlite3.Connection) -> AppState:
    row = conn.execute("SELECT value FROM app_state WHERE key='state'").fetchone()
    return AppState.model_validate_json(row["value"]) if row else AppState()


def write_state(conn: sqlite3.Connection, st: AppState) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES ('state', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (st.model_dump_json(),),
    )


def record_event(conn: sqlite3.Connection, event: Event) -> bool:
    """Insert an event ONLY if Helm is watching right now.

    The check and the insert are one statement, so there's no window where a
    collector that read "watching" a moment ago can write after a pause, stop,
    or purge. Returns True if the event was stored.
    """
    cur = conn.execute(
        """
        INSERT INTO events (session_id, ts, kind, app, data)
        SELECT json_extract(value, '$.session_id'), ?, ?, ?, ?
        FROM app_state
        WHERE key = 'state' AND json_extract(value, '$.state') = 'watching'
        """,
        (event.ts, event.kind, event.app, json.dumps(event.data)),
    )
    return cur.rowcount == 1
