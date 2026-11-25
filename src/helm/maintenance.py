"""Retention (24h raw-event deletion) and Stop & delete everything."""
from __future__ import annotations

import shutil
import sqlite3
import time
from typing import Optional

from . import state
from .config import Config
from .db import DATA_MARKER, audit, connect


def prune(conn: sqlite3.Connection, retention_hours: float, now: Optional[float] = None) -> int:
    """Delete raw events older than the retention window. Returns rows deleted."""
    cutoff = (time.time() if now is None else now) - retention_hours * 3600
    n = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
    # full audits hold folder names: same retention as raw events (the cloud-safe
    # view lives on in session_analyses)
    n += conn.execute("DELETE FROM fs_audits WHERE created_at < ?", (cutoff,)).rowcount
    if n:
        audit(conn, "prune", f"deleted={n} older_than_h={retention_hours}")
    return n


def purge_everything(cfg: Config) -> list[str]:
    """Stop capture, then delete the whole data folder. Returns what was removed.

    Order matters: flip state to off *first* (so the DB-level capture guard
    rejects any in-flight write), then delete. Config and never_watch.yaml live
    outside data/ and are kept on purpose.
    """
    data_dir = cfg.data_dir
    if not data_dir.exists():
        return []
    if not (data_dir / DATA_MARKER).exists():
        raise RuntimeError(f"{data_dir} has no {DATA_MARKER} marker; refusing to delete it")
    if cfg.db_path.exists():
        with connect(cfg.db_path) as conn:
            state.stop(conn, reason="purged")
            # Undo config changes automations made (aliases, the ~/.zshrc line) so
            # nothing HELM-managed is left behind once its records are gone. Files
            # automations moved stay where they are (callers warn about this).
            from .automations import HelmExecutor
            ex = HelmExecutor(conn)
            for row in conn.execute("SELECT * FROM automations WHERE status='active'").fetchall():
                try:
                    ex.uninstall(row)
                except Exception:
                    pass
    removed = sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*"))
    shutil.rmtree(data_dir)
    return removed
