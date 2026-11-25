"""The capture loop: one `tick()` per second, all metadata, all guarded.

Per tick:
  1. Off, or paused by you → probe nothing at all.
  2. Snapshot the frontmost app (+ Chrome tab if Chrome is in front).
  3. Never-watch app/site or incognito window → auto-pause; leaving it → auto-resume.
     The probe result that triggered it is discarded, never stored.
  4. Watching → emit events for what *changed*, through db.record_event (which
     refuses to write unless state == watching).

OS calls are injected (`probes`) so the logic is unit-tested without a Mac session.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import state
from .browser import reduce_url
from .db import connect, read_state, record_event
from .privacy import NeverWatch
from .schema import Event

log = logging.getLogger("helm")

IDLE_AFTER_S = 60          # no input for this long = idle
TITLE_EVERY_S = 2          # re-read the window title at most this often
CHROME_EVERY_S = 2
FILES_EVERY_S = 5
BROWSERS = {"com.google.Chrome"}  # page titles = page content: never record browser window titles
WATCH_FOLDERS = ("Downloads", "Desktop", "Documents")
TEMP_EXTS = {".crdownload", ".download", ".part", ".tmp", ".partial"}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PATH = re.compile(r"(?:~|/)[\w .@+-]*(?:/[\w .@+-]+)+")
_LONGNUM = re.compile(r"\d{5,}")


def sanitize_title(title: str) -> str:
    """Keep the gist ('report.py — helm — Visual Studio Code'), drop identifiers."""
    t = _EMAIL.sub("<email>", title)
    t = _PATH.sub(lambda m: Path(m.group(0).rstrip()).name or "<path>", t)
    t = _LONGNUM.sub("<num>", t)
    return t.strip()[:120]


def activity_tag(bundle_id: str | None, title: str | None) -> Optional[str]:
    """Coarse sub-activity the cloud summary may use (titles themselves are never sent)."""
    if title and bundle_id in ("com.apple.Terminal", "com.microsoft.VSCode", "com.googlecode.iterm2",
                               "com.mitchellh.ghostty") and re.search(r"\bclaude\b", title, re.I):
        return "claude_code"
    return None


# ---- folders ---------------------------------------------------------------

@dataclass
class _Entry:
    root: str
    rel: str
    ext: str


class FolderWatcher:
    """Polls Downloads/Desktop/Documents (2 levels deep) for created/moved/removed files.

    Tracks inodes so a drag from Downloads into Documents/School shows up as a
    *move*. Emits folder names and extensions only, never file names.
    """

    def __init__(self, home: Path, roots=WATCH_FOLDERS, max_entries: int = 20000):
        self.roots = {r: home / r for r in roots}
        self.max_entries = max_entries
        self.prev: dict[int, _Entry] | None = None
        self.unreadable: set[str] = set()

    def _scan(self) -> dict[int, _Entry]:
        out: dict[int, _Entry] = {}
        for name, root in self.roots.items():
            stack = [(root, 0)]
            while stack and len(out) < self.max_entries:
                d, depth = stack.pop()
                try:
                    with os.scandir(d) as it:
                        for e in it:
                            if e.name.startswith("."):
                                continue
                            try:
                                st = e.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            out[st.st_ino] = _Entry(name, os.path.relpath(e.path, root),
                                                    Path(e.name).suffix.lower() if e.is_file() else "/")
                            if e.is_dir(follow_symlinks=False) and depth < 1 and not e.name.endswith((".app", ".photoslibrary")):
                                stack.append((Path(e.path), depth + 1))
                    self.unreadable.discard(name)
                except PermissionError:
                    self.unreadable.add(name)  # macOS Files & Folders not granted yet
                except FileNotFoundError:
                    pass
        return out

    def poll(self) -> list[dict]:
        cur = self._scan()
        if self.prev is None:
            self.prev = cur
            return []
        events = []
        for ino, e in cur.items():
            old = self.prev.get(ino)
            if old is None:
                if e.ext not in TEMP_EXTS:
                    events.append({"op": "created", "folder": e.root, "sub": "/" in e.rel, "ext": e.ext})
            elif (old.root, old.rel) != (e.root, e.rel):
                if old.ext in TEMP_EXTS and e.ext not in TEMP_EXTS:
                    events.append({"op": "downloaded", "folder": e.root, "sub": "/" in e.rel, "ext": e.ext})
                elif old.root != e.root or os.path.dirname(old.rel) != os.path.dirname(e.rel):
                    events.append({"op": "moved", "from_folder": old.root, "from_sub": "/" in old.rel,
                                   "folder": e.root, "sub": "/" in e.rel, "ext": e.ext})
                else:
                    events.append({"op": "renamed", "folder": e.root, "ext": e.ext})
        for ino, old in self.prev.items():
            if ino not in cur and old.ext not in TEMP_EXTS:
                events.append({"op": "removed", "folder": old.root, "sub": "/" in old.rel, "ext": old.ext})
        self.prev = cur
        return events


# ---- the sampler -----------------------------------------------------------

@dataclass
class Probes:
    snapshot: Callable[[], object]                       # -> macos.Snapshot-like
    chrome_tab: Callable[[], Optional[tuple[bool, str]]] # -> (incognito, url) | None
    window_title: Callable[[int], Optional[str]]
    folders: Optional[FolderWatcher] = None
    screen_locked: Callable[[], bool] = lambda: False
    clicks: Callable[[], int] = lambda: 0                       # clicks since last call (then reset)
    app_category: Callable[[Optional[str], Optional[int]], Optional[str]] = lambda b, p: None


GAP_S = 5.0        # ticks further apart than this = the Mac slept / the app stalled
MAX_CREDIT_S = 2.0 # never credit more than this per tick as active time
CLICKS_FLUSH_S = 15.0


@dataclass
class Sampler:
    """One tick per second. Robustness rules:
      * every probe is fail-soft: an exception is counted, logged, and skipped;
        it never stops capture or leaves state inconsistent
      * gaps (sleep, lid closed, stalled process) are recorded as idle, never as work
      * locked screen = idle, and nothing is probed
      * active time accrues only while watching, unlocked and not idle
    """
    db_path: Path
    never_watch: NeverWatch
    probes: Probes
    _app: Optional[str] = None
    _title: Optional[str] = None
    _page: Optional[tuple[str, str]] = None
    _clip: Optional[int] = None
    _idle: bool = False
    _t_title: float = 0.0
    _t_chrome: float = 0.0
    _t_files: float = 0.0
    _last_tick: Optional[float] = None
    _last_chrome: Optional[tuple[bool, str]] = None
    _clicks: int = 0
    _t_clicks: float = 0.0
    stats: dict = field(default_factory=lambda: {"ticks": 0, "stored": 0, "errors": {}})

    def reset(self) -> None:
        self._app = self._title = self._page = self._clip = None
        self._idle = False
        self._last_chrome = None
        self._clicks = 0
        self._safe("clicks", self.probes.clicks, default=0)  # drop clicks from the unwatched period

    def _safe(self, name: str, fn, *args, default=None):
        try:
            return fn(*args)
        except Exception:
            errs = self.stats["errors"]
            errs[name] = errs.get(name, 0) + 1
            if errs[name] in (1, 10, 100) or errs[name] % 1000 == 0:
                log.exception("probe %s failed (%d so far); capture continues", name, errs[name])
            return default

    def tick(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        prev, self._last_tick = self._last_tick, now
        with connect(self.db_path) as conn:
            st = read_state(conn)
            if st.state == "off" or (st.state == "paused" and st.pause_reason != "never_watch"):
                self.reset()
                return  # (1) probe nothing (the click count is discarded, not read)
            self.stats["ticks"] += 1

            def emit(kind, data, app=None, ts=now):
                if record_event(conn, Event(kind=kind, ts=ts, app=app, data=data)):
                    self.stats["stored"] += 1

            # Sleep / stall: the time between ticks was not work. Mark it idle explicitly.
            if prev is not None and now - prev > GAP_S and st.state == "watching":
                emit("idle", {"state": "idle", "idle_s": 0, "cause": "gap"}, ts=prev)
                emit("idle", {"state": "active", "cause": "gap"}, ts=now)
                self.reset()  # re-baseline app/clipboard after the gap
                prev = None

            if self._safe("screen_locked", self.probes.screen_locked, default=False):
                if not self._idle and st.state == "watching":
                    emit("idle", {"state": "idle", "idle_s": 0, "cause": "locked"})
                self.reset()
                self._idle = True
                return

            snap = self._safe("snapshot", self.probes.snapshot)
            if snap is None:
                return

            # (2)+(3) privacy check first, on fresh data
            chrome = None
            if snap.bundle_id in BROWSERS and (now - self._t_chrome >= CHROME_EVERY_S or st.state == "paused"
                                               or self._last_chrome is None):
                chrome = self._safe("chrome_tab", self.probes.chrome_tab)
                self._last_chrome, self._t_chrome = chrome, now
            elif snap.bundle_id in BROWSERS:
                chrome = self._last_chrome
            page = reduce_url(chrome[1]) if chrome else None
            blocked = self.never_watch.check(
                bundle_id=snap.bundle_id, app_name=snap.app_name,
                domain=page[0] if page else None, private_window=bool(chrome and chrome[0]))
            if blocked:
                if st.state == "watching" or st.blocked_by != blocked:
                    state.pause(conn, "never_watch", blocked_by=blocked, now=now)
                self.reset()
                return
            if st.state == "paused":  # was auto-paused, now clear
                state.resume(conn, auto=True, now=now)
                self.reset()

            # (4) emit changes
            a = snap.bundle_id
            self._clicks += self._safe("clicks", self.probes.clicks, default=0) or 0
            if self._app is not None and (a != self._app or now - self._t_clicks >= CLICKS_FLUSH_S):
                if self._clicks:
                    emit("clicks", {"count": self._clicks}, app=self._app)  # credited to the app clicked in
                self._clicks, self._t_clicks = 0, now
            if a != self._app:
                cat = self._safe("app_category", self.probes.app_category, a, snap.pid)
                emit("app_focus", {"name": snap.app_name, **({"category": cat} if cat else {})}, app=a)
                self._app, self._title, self._page = a, None, None
                self._t_title = 0.0

            if a not in BROWSERS and snap.pid and now - self._t_title >= TITLE_EVERY_S:
                self._t_title = now
                raw = self._safe("window_title", self.probes.window_title, snap.pid)
                if raw:
                    t = sanitize_title(raw)
                    if t != self._title:
                        self._title = t
                        data = {"title": t}
                        tag = activity_tag(a, raw)
                        if tag:
                            data["activity"] = tag
                        emit("window_title", data, app=a)

            if page and page != self._page:
                self._page = page
                emit("browser_nav", {"domain": page[0], "page_type": page[1]}, app=a)

            if self._clip is None:
                self._clip = snap.clipboard_count
            elif snap.clipboard_count != self._clip:
                emit("clipboard_change", {"delta": snap.clipboard_count - self._clip}, app=a)
                self._clip = snap.clipboard_count

            idle = snap.idle_s >= IDLE_AFTER_S
            if idle != self._idle:
                self._idle = idle
                emit("idle", {"state": "idle" if idle else "active", "idle_s": round(snap.idle_s)})

            # active time: only real, attended, watched seconds count toward the session
            if not idle and prev is not None:
                state.add_active(conn, st.session_id, min(now - prev, MAX_CREDIT_S))

            # folder polling in-tick only when no background thread owns it (tests / CLI fallback)
            if self.probes.folders and now - self._t_files >= FILES_EVERY_S:
                self._t_files = now
                for fe in self._safe("folders", self.probes.folders.poll, default=[]):
                    emit("file_event", fe)

    def save_diagnostics(self) -> None:
        if not self.stats["errors"]:
            return
        import json as _json
        with connect(self.db_path) as conn:
            st = read_state(conn)
            sid = st.session_id or conn.execute("SELECT MAX(id) FROM sessions").fetchone()[0]
            if sid:
                conn.execute("UPDATE sessions SET probe_errors=? WHERE id=?",
                             (_json.dumps(self.stats["errors"]), sid))


class FolderThread:
    """Folder scanning off the main thread (a big Documents folder must not freeze the UI).

    Scans only while watching. Whenever capture isn't watching, its baseline is dropped,
    so changes made during a pause/never-watch period are never reported later.
    """

    def __init__(self, db_path: Path, watcher: FolderWatcher, every_s: float = FILES_EVERY_S):
        import threading
        self.db_path, self.watcher, self.every_s = db_path, watcher, every_s
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="helm-folders", daemon=True)
        self.errors = 0

    def start(self) -> "FolderThread":
        self._t.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def step(self) -> int:
        with connect(self.db_path) as conn:
            if read_state(conn).state != "watching":
                self.watcher.prev = None
                return 0
        events = self.watcher.poll()
        n = 0
        with connect(self.db_path) as conn:
            for fe in events:
                n += record_event(conn, Event(kind="file_event", data=fe))
        return n

    def _run(self) -> None:
        while not self._stop.wait(self.every_s):
            try:
                self.step()
            except Exception:
                self.errors += 1
                if self.errors in (1, 10, 100):
                    log.exception("folder scan failed (%d so far); capture continues", self.errors)


def mac_sampler(db_path: Path, never_watch: NeverWatch, folders_in_thread: bool = True) -> Sampler:
    """Real macOS probes. With folders_in_thread, the caller should also start
    `FolderThread(db_path, FolderWatcher(Path.home())).start()`."""
    from . import macos
    chrome = macos.ChromeProbe()
    try:
        counter = macos.ClickCounter()
        clicks = counter.take
    except Exception:
        log.exception("click counter unavailable; clicks won't be counted")
        clicks = lambda: 0
    return Sampler(db_path, never_watch, Probes(
        snapshot=macos.snapshot,
        chrome_tab=chrome.front_tab,
        window_title=macos.focused_window_title,
        folders=None if folders_in_thread else FolderWatcher(Path.home()),
        screen_locked=macos.screen_locked,
        clicks=clicks,
        app_category=macos.app_category,
    ))


class CaptureLock:
    """Only one process (menu bar or `helm session`) samples at a time."""

    def __init__(self):
        import tempfile
        self.path = Path(tempfile.gettempdir()) / "helm-capture.lock"
        self.fh = None

    def acquire(self) -> bool:
        import fcntl
        if self.fh:
            return True
        fh = open(self.path, "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        self.fh = fh
        return True

    def release(self) -> None:
        if self.fh:
            self.fh.close()  # closing drops the flock
            self.fh = None
