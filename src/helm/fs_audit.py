"""File-system audit: what Downloads / Desktop / Documents look like right now.

Runs once at the start of a session (background thread, time-boxed). File names
are read *in memory* only to classify (screenshot? duplicate? installer?) and are
never stored. What's stored locally: counts by type and age, sizes, clutter, and
folder names (depth 1) with their file counts. What the cloud agent may see:
the same numbers; folder names only if `share_folder_names: true` in config.
Read-only: never opens file contents, never moves or deletes anything.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Optional

ROOTS = ("Downloads", "Desktop", "Documents")
MAX_DEPTH = 3
MAX_FILES = 60000
TIME_BUDGET_S = 8.0
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "Library", ".Trash"}
SKIP_SUFFIXES = (".app", ".photoslibrary", ".bundle", ".framework")

TYPES = {
    "pdf": {".pdf"},
    "documents": {".doc", ".docx", ".pages", ".txt", ".rtf", ".md", ".odt"},
    "spreadsheets": {".xls", ".xlsx", ".csv", ".numbers", ".tsv"},
    "presentations": {".ppt", ".pptx", ".key"},
    "images": {".png", ".jpg", ".jpeg", ".heic", ".gif", ".webp", ".svg", ".tiff"},
    "video": {".mov", ".mp4", ".m4v", ".avi", ".mkv"},
    "audio": {".mp3", ".m4a", ".wav", ".aac"},
    "archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz"},
    "installers": {".dmg", ".pkg", ".exe", ".msi"},
    "code": {".py", ".js", ".ts", ".tsx", ".ipynb", ".json", ".html", ".css", ".java", ".c", ".cpp",
             ".go", ".rs", ".sh", ".yaml", ".yml"},
}
_EXT_TYPE = {e: t for t, exts in TYPES.items() for e in exts}
_SCREENSHOT = re.compile(r"^(screenshot|screen shot|cleanshot|capture)[ _-]", re.I)
_DUP = re.compile(r"( \(\d+\)| copy( \d+)?|-\d)$", re.I)


def _age_bucket(age_days: float) -> str:
    return "<7d" if age_days < 7 else ("7-90d" if age_days < 90 else ">90d")


def audit_root(root: Path, now: float, deadline: float, budget: list) -> dict:
    if not root.exists():
        return {"missing": True}
    try:
        os.listdir(root)
    except PermissionError:
        return {"unreadable": True}  # macOS Files & Folders not granted
    by_type, age = Counter(), Counter()
    sub_files: Counter = Counter()
    sub_types: dict[str, Counter] = {}
    files = top = folders = screenshots = dup_like = 0
    size = 0
    size_ext: Counter = Counter()
    truncated = False
    stack = [(root, 0, None)]
    while stack:
        d, depth, top_sub = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                if e.name.startswith("."):
                    continue
                if time.monotonic() > deadline or budget[0] <= 0:
                    truncated = True
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name in SKIP_DIRS or e.name.endswith(SKIP_SUFFIXES):
                            continue
                        folders += 1
                        if depth + 1 < MAX_DEPTH:
                            stack.append((Path(e.path), depth + 1, top_sub or e.name))
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                budget[0] -= 1
                files += 1
                stem, ext = os.path.splitext(e.name)
                ext = ext.lower()
                t = "screenshots" if _SCREENSHOT.match(e.name) else _EXT_TYPE.get(ext, "other")
                by_type[t] += 1
                screenshots += t == "screenshots"
                dup_like += bool(_DUP.search(stem))
                if st.st_size > 10_000:
                    size_ext[(st.st_size, ext)] += 1
                size += st.st_size
                age[_age_bucket((now - max(st.st_mtime, getattr(st, "st_birthtime", 0))) / 86400)] += 1
                if depth == 0:
                    top += 1
                else:
                    sub_files[top_sub] += 1
                    sub_types.setdefault(top_sub, Counter())[t] += 1
        if truncated:
            break
    same_size_dups = sum(n - 1 for n in size_ext.values() if n > 1)
    return {
        "files": files, "top_level_files": top, "folders": folders,
        "size_mb": round(size / 1e6, 1), "by_type": dict(by_type.most_common()),
        "age": dict(age), "screenshots": screenshots,
        "installers": by_type.get("installers", 0),
        "duplicate_like": max(dup_like, same_size_dups),
        "subfolders": [{"name": n, "files": c, "mostly": sub_types[n].most_common(1)[0][0]}
                       for n, c in sub_files.most_common(20)],
        "truncated": truncated,
    }


def audit(home: Path, roots=ROOTS, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    deadline = time.monotonic() + TIME_BUDGET_S
    budget = [MAX_FILES]
    return {"taken_at": now, "roots": {r: audit_root(home / r, now, deadline, budget) for r in roots}}


def cloud_view(a: dict, share_folder_names: bool = False) -> dict:
    """What the agent may see. Folder names only when the user opted in."""
    out = {}
    for name, r in a["roots"].items():
        if r.get("missing") or r.get("unreadable"):
            out[name] = {"available": False}
            continue
        v = {k: r[k] for k in ("files", "top_level_files", "folders", "size_mb", "by_type", "age",
                               "screenshots", "installers", "duplicate_like", "truncated")}
        v["subfolders"] = [({"name": s["name"]} if share_folder_names else {}) | {"files": s["files"], "mostly": s["mostly"]}
                           for s in r["subfolders"][:12]]
        out[name] = v
    return out


def save(conn: sqlite3.Connection, session_id: int, a: dict) -> None:
    conn.execute("INSERT INTO fs_audits (session_id, created_at, audit) VALUES (?,?,?)"
                 " ON CONFLICT(session_id) DO UPDATE SET audit=excluded.audit, created_at=excluded.created_at",
                 (session_id, a["taken_at"], json.dumps(a)))


def load(conn: sqlite3.Connection, session_id: int) -> Optional[dict]:
    row = conn.execute("SELECT audit FROM fs_audits WHERE session_id=?", (session_id,)).fetchone()
    return json.loads(row[0]) if row else None


def run_in_background(db_path: Path, session_id: int, home: Optional[Path] = None) -> None:
    import logging
    import threading

    from .db import connect

    def work():
        try:
            a = audit(home or Path.home())
            with connect(db_path) as conn:
                save(conn, session_id, a)
        except Exception:
            logging.getLogger("helm").exception("file-system audit failed")

    threading.Thread(target=work, name="helm-fs-audit", daemon=True).start()
