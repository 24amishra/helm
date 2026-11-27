"""Background mode: HELM keeps learning while it's open, and can design ahead.

Two switches (in ~/helm/settings.json, off by default):

  background          keep watching in rolling sessions (chunk_minutes each) whenever
                      HELM is open and nothing is paused. Each chunk ends like any session:
                      patterns → recommendations (and live recs during it).
  background_design   when a recommendation HELM can build appears, design it ahead with
                      Claude (the same request "Set it up" sends; at most design_per_day),
                      including all checks against this Mac. It is NOT installed: you get a
                      "ready to review" recommendation and approve it in one click.

Every install still needs your approval (CLAUDE.md #9). Pausing, the hotkey and the
never-watch list work exactly as in a normal session; pressing Stop turns background off.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

DEFAULTS = {
    "background": False,
    "background_design": False,
    "design_per_day": 3,
    "chunk_minutes": 60,
}
DESIGN_EVERY_S = 120


def _path(home: Path) -> Path:
    return home / "settings.json"


def load(home: Path) -> dict:
    try:
        data = json.loads(_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {
        **DEFAULTS,
        **{
            k: v
            for k, v in (data if isinstance(data, dict) else {}).items()
            if k in DEFAULTS
        },
    }


def save(home: Path, **changes) -> dict:
    cur = load(home)
    for k, v in changes.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown setting {k}")
        cur[k] = type(DEFAULTS[k])(v)
    cur["design_per_day"] = max(0, min(int(cur["design_per_day"]), 10))
    cur["chunk_minutes"] = max(15, min(int(cur["chunk_minutes"]), 240))
    home.mkdir(parents=True, exist_ok=True)
    tmp = _path(home).with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    tmp.replace(_path(home))
    return cur


# ---- designing ahead -----------------------------------------------------------------------


def _buildable(d: dict) -> bool:
    return (
        bool(d.get("helm_can_set_up"))
        or d.get("category") == "automation"
        or d.get("generator")
        in (
            "local",
            "live",
            "audit",
        )
    )


def designs_today(conn: sqlite3.Connection, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return conn.execute(
        "SELECT COUNT(*) FROM recommendations WHERE json_extract(details, '$.prebuild_attempted_at') > ?",
        (now - 86400,),
    ).fetchone()[0]


def next_to_design(conn: sqlite3.Connection) -> int | None:
    """The best pending rec HELM could build that hasn't been designed (or tried) yet."""
    rows = conn.execute(
        "SELECT id, details, score FROM recommendations WHERE status IN ('pending','shown') ORDER BY score DESC"
    ).fetchall()
    best = None
    for r in rows:
        d = json.loads(r["details"] or "{}")
        if not _buildable(d) or d.get("prebuilt") or d.get("prebuild_attempted_at"):
            continue
        rank = (
            0
            if d.get("generator") == "live"
            else 1
            if d.get("based_on") == "observed_session"
            else 2
        )
        if best is None or rank < best[0]:
            best = (rank, r["id"])
    return best[1] if best else None


def _update_details(conn: sqlite3.Connection, rec_id: int, **kv) -> None:
    d = json.loads(
        conn.execute(
            "SELECT details FROM recommendations WHERE id=?", (rec_id,)
        ).fetchone()[0]
        or "{}"
    )
    d.update(kv)
    conn.execute(
        "UPDATE recommendations SET details=? WHERE id=?", (json.dumps(d), rec_id)
    )


def prebuild(cfg, rec_id: int, design: Callable | None = None) -> dict:
    """Design one recommendation ahead (no install). → {"ok", "title", "error"}."""
    from . import automations as am
    from . import builder, consultant
    from .db import connect
    from .setup_flow import SetupFlow

    flow = SetupFlow(cfg, rec_id, emit=lambda s: None)
    flow.open()  # same payload "Set it up" would send
    now = time.time()
    with connect(cfg.db_path) as conn:
        _update_details(conn, rec_id, prebuild_attempted_at=now)
    try:
        if design is not None:
            draft = design(flow.payload, flow.prof)
        else:
            draft = builder.build_with_claude(
                flow.payload,
                flow.prof,
                consultant.tool_loop,
                model=cfg.consultant_model,
                effort=cfg.builder_effort,
                max_searches=0,
                env_file=cfg.home / ".env",
            )
        spec = draft.finalize({i["key"]: i["default"] for i in draft.inputs})
        problems = am.verify(spec, flow.prof)
    except Exception as e:  # noqa: BLE001  (any failure just means "not ready"; recorded for the person)
        from .errors import one_line

        with connect(cfg.db_path) as conn:
            _update_details(conn, rec_id, prebuild_error=one_line(e), prebuild_detail=str(e)[:300])
        return {"ok": False, "title": flow.title, "error": one_line(e)}
    with connect(cfg.db_path) as conn:
        _update_details(
            conn,
            rec_id,
            prebuilt={
                "raw": draft.raw,
                "inputs": draft.inputs,
                "why": draft.why,
                "built_by": draft.built_by,
            },
            prebuilt_at=time.time(),
            prebuilt_problems=problems,
        )
    return {"ok": not problems, "title": spec.title, "error": "; ".join(problems)}


def stored_draft(details: dict):
    """The draft designed ahead, if any (used by the setup flow instead of asking Claude again)."""
    from .builder import Draft

    pb = details.get("prebuilt")
    if not pb:
        return None
    return Draft(
        pb["raw"],
        pb.get("inputs") or [],
        why=pb.get("why", ""),
        built_by=pb.get("built_by", "claude"),
    )
