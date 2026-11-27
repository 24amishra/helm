"""HELM's controller: menu-bar icon + the app window + capture + sessions + runner.

Menu bar (always visible, minimal):   ○ Helm off · ◉ 12m watching · ‖ Paused
    status line · time saved · Open HELM… · Pause/Resume (hotkey) · Quit
Everything else lives in the HELM window (ui/app.html via ui_window.AppWindow).

The controller holds no state of its own: a 1-second timer reads the DB, drives
capture while a session runs, finishes sessions, and pushes live status to the window.
"""
from __future__ import annotations

import fcntl
import logging
import logging.handlers
import tempfile
import time
from pathlib import Path

import rumps
from AppKit import NSApplication

from . import maintenance, state
from .capture import CaptureLock, FolderThread, FolderWatcher, mac_sampler
from .config import Config, load_config
from .db import connect, read_state
from .privacy import NeverWatch

log = logging.getLogger("helm")
PRUNE_EVERY_S = 15 * 60
LIVE_CHECK_EVERY_S = 60   # mid-session recommendations (live_recs.check)


class _ReopeningFileHandler(logging.handlers.WatchedFileHandler):
    """Survives `Stop & delete everything` removing the log folder under us."""

    def _open(self):
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return super()._open()


def _setup_logging(cfg: Config) -> None:
    # Logs record actions and errors only, never activity data.
    h = _ReopeningFileHandler(cfg.log_dir / "helm.log", delay=True)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)


def _single_instance_lock():
    fh = open(Path(tempfile.gettempdir()) / "helm-menubar.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("HELM is already running.")
    return fh


def _parse_hotkey(spec: str):
    from quickmachotkey import constants as c
    mods = {"ctrl": c.controlKey, "control": c.controlKey, "option": c.optionKey, "alt": c.optionKey,
            "cmd": c.cmdKey, "command": c.cmdKey, "shift": c.shiftKey}
    *mod_names, key = [p.strip().lower() for p in spec.split("+")]
    mask = 0
    for m in mod_names:
        mask |= mods[m]
    return getattr(c, f"kVK_ANSI_{key.upper()}"), c.ModifierKey(mask)


def _pretty_hotkey(spec: str) -> str:
    sym = {"ctrl": "⌃", "control": "⌃", "option": "⌥", "alt": "⌥", "shift": "⇧", "cmd": "⌘", "command": "⌘"}
    *mods, key = [p.strip().lower() for p in spec.split("+")]
    order = ["ctrl", "control", "option", "alt", "shift", "cmd", "command"]
    return "".join(sym[m] for m in sorted(mods, key=order.index)) + key.upper()


def onboarded(cfg: Config) -> bool:
    import json
    p = cfg.home / "onboarding.json"
    try:
        return bool(json.loads(p.read_text(encoding="utf-8")).get("done"))
    except Exception:
        return False


class HelmApp(rumps.App):
    def __init__(self, cfg: Config):
        super().__init__("Helm", title="○ Helm", quit_button=None)
        self.cfg = cfg
        self.hk = _pretty_hotkey(cfg.hotkey)
        self.status_item = rumps.MenuItem("Not watching")
        self.saved_item = rumps.MenuItem("⏱ Saved so far: 0s")
        self.pause_item = rumps.MenuItem(f"Pause  ({self.hk})", callback=lambda _: self.toggle_pause("user"))
        self.menu = [self.status_item, self.saved_item, None,
                     rumps.MenuItem("Open HELM…", callback=lambda _: self.open_window()),
                     self.pause_item, None,
                     rumps.MenuItem("Quit HELM", callback=self.on_quit)]
        self.lock = CaptureLock()
        self.sampler = None
        self.folders: FolderThread | None = None
        self.window = None
        self._last_prune = 0.0
        self._t_auto_refresh_check = 0.0
        self._t_live_check = 0.0
        self._live_busy = False
        self._t_design = 0.0
        self._design_busy = False
        from . import background
        self._bg = background.load(cfg.home)
        self.never_watch = NeverWatch.load(cfg.never_watch_path)

        # Crash recovery: an orphaned "watching" session becomes a resumable pause.
        if self.lock.acquire():
            with connect(cfg.db_path) as conn:
                if state.interrupt_if_orphaned(conn):
                    log.info("previous session paused as interrupted on startup (resumable)")
            self.lock.release()

        from .automations import Runner
        self.runner = Runner(cfg.db_path, on_run=self._on_run).start()   # rules run only while HELM is open
        self._register_hotkey()
        rumps.Timer(self.tick, 1).start()
        if not onboarded(cfg):
            self._first = rumps.Timer(self._first_open, 0.5)   # first launch: welcome flow
            self._first.start()

    # ---- window ----------------------------------------------------------------------
    def _first_open(self, timer):
        timer.stop()
        self.open_window()

    def open_window(self, route: str | None = None) -> None:
        from .api import Api
        from .ui_window import AppWindow
        if self.window is None:
            self.window = AppWindow(lambda emit, resolve: Api(self.cfg, emit, resolve, app=self))
        self.window.show(route)

    def emit(self, event: str, data: dict) -> None:
        if self.window is not None:
            self.window.emit(event, data)

    # ---- hotkey ------------------------------------------------------------------------
    def _register_hotkey(self) -> None:
        from quickmachotkey import quickHotKey
        vk, mask = _parse_hotkey(self.cfg.hotkey)

        @quickHotKey(virtualKey=vk, modifierMask=mask)
        def _toggle() -> None:
            self.toggle_pause("hotkey")

        self._hotkey = _toggle

    # ---- actions the window (api.py) calls ------------------------------------------------
    def start_session(self, minutes: int) -> None:
        if not self.lock.acquire():
            raise RuntimeError("A `helm session` is already running in a terminal.")
        from . import fs_audit
        with connect(self.cfg.db_path) as conn:
            st = read_state(conn)
            if st.state == "paused" and st.pause_reason == "interrupted":
                state.resume(conn)       # continue the interrupted session; minutes kept
                return
            st = state.start(conn, minutes)
            maintenance.prune(conn, self.cfg.retention_hours)
        fs_audit.run_in_background(self.cfg.db_path, st.session_id)

    def toggle_pause(self, reason: str = "user") -> None:
        with connect(self.cfg.db_path) as conn:
            st = read_state(conn)
            if st.state == "watching" or (st.state == "paused" and st.pause_reason == "never_watch"):
                state.pause(conn, reason)
            elif st.state == "paused":
                if st.pause_reason == "interrupted" and not self.lock.acquire():
                    return
                state.resume(conn)
        self.tick(None)

    def reload_never_watch(self) -> None:
        self.never_watch = NeverWatch.load(self.cfg.never_watch_path)
        if self.sampler:
            self.sampler.never_watch = self.never_watch

    def before_purge(self) -> None:
        if self.folders:
            self.folders.stop()
            self.folders = None
        self.sampler = None
        self.lock.release()

    # ---- background events ------------------------------------------------------------------
    def _on_run(self, aid: int, run_id: int) -> None:
        """Runner thread: an automation just ran. Tell the user (notification + window)."""
        from PyObjCTools import AppHelper
        from .automations import describe_run
        with connect(self.cfg.db_path) as conn:
            title, line = describe_run(conn, run_id)

        def show():
            try:
                rumps.notification("HELM", title, line)
            except Exception:
                log.info("ran: %s: %s", title, line)
            self.emit("ran", {"title": title, "line": line})
        AppHelper.callAfter(show)

    def _session_finished(self, sid: int, reason: str) -> None:
        from .cli import analyze_and_save
        notices: list = []
        try:
            with connect(self.cfg.db_path) as conn:
                n = analyze_and_save(conn, sid, notices)
        except Exception:
            log.exception("session analysis failed")
            n = 0
        for msg in notices:
            try:
                rumps.notification("HELM", "", msg)
            except Exception:
                pass
        quiet = self._bg.get("background") and n == 0   # rolling background chunks: only speak up if useful
        if not quiet:
            try:
                rumps.notification("HELM", "Your session is done" if not self._bg.get("background")
                                   else "HELM learned something new", "Open HELM to see what it found.",
                                   data={"open": "recs"})
            except Exception:
                pass
        self.emit("session_done", {"session_id": sid, "patterns": n, "reason": reason,
                                   "background": bool(self._bg.get("background"))})

    # ---- the 1-second heartbeat --------------------------------------------------------------
    def tick(self, _):
        try:
            self._tick()
        except Exception:
            log.exception("tick failed")

    def _tick(self) -> None:
        now = time.time()
        finished_sid, reason = None, ""
        with connect(self.cfg.db_path) as conn:
            if now - self._last_prune > PRUNE_EVERY_S:
                maintenance.prune(conn, self.cfg.retention_hours, now)
                self._last_prune = now
            st = read_state(conn)
            left = state.session_remaining(conn, now)
            done = left is not None and left <= 0
            if st.state != "off" and self.lock.fh and (done or state.session_expired(conn, now)):
                finished_sid, reason = st.session_id, "completed" if done else "expired"
                if self.sampler:
                    self.sampler.save_diagnostics()
                st = state.stop(conn, reason=reason, now=now)

        if st.state != "off" and self.lock.fh:
            if self.sampler is None:
                self.sampler = mac_sampler(self.cfg.db_path, self.never_watch)
                self.folders = FolderThread(self.cfg.db_path, FolderWatcher(Path.home())).start()
            self.sampler.tick(now)
        elif st.state == "off":
            self.lock.release()
            self.sampler = None
            if self.folders:
                self.folders.stop()
                self.folders = None

        if finished_sid is not None:
            self._session_finished(finished_sid, reason)
        elif st.state == "watching" and now - self._t_live_check >= LIVE_CHECK_EVERY_S:
            self._t_live_check = now
            self._maybe_live_rec(st.session_id)
        self._background(st, now, just_finished=finished_sid is not None)

        # menu bar
        mins = max(1, int((left or 0) // 60 + (1 if (left or 0) % 60 else 0)))
        if st.state == "off":
            self.title, self.status_item.title = "○ Helm", "Not watching"
            self.pause_item.title = f"Pause  ({self.hk})"
            self.pause_item.set_callback(None)
        elif st.state == "watching":
            self.title, self.status_item.title = f"◉ {mins}m", f"Watching: {mins} active min to go"
            self.pause_item.title = f"Pause  ({self.hk})"
            self.pause_item.set_callback(lambda _: self.toggle_pause("user"))
        else:
            self.title = "‖ Paused"
            self.status_item.title = {"user": "Paused by you", "hotkey": "Paused by hotkey",
                                      "never_watch": f"Paused automatically: {st.blocked_by}",
                                      "interrupted": "Paused: resume to continue"}[st.pause_reason]
            self.pause_item.title = f"Resume  ({self.hk})"
            self.pause_item.set_callback(lambda _: self.toggle_pause("user"))

        if self.window is not None and self.window.is_open:
            self.emit("status", self.window.api.status())
        if int(now) % 5 == 0:
            from .learning import fmt_duration, time_saved
            with connect(self.cfg.db_path) as conn:
                self.saved_item.title = f"⏱ Saved so far: {fmt_duration(time_saved(conn))}"
        if st.state == "off":
            self._maybe_auto_refresh(now)

    def _maybe_live_rec(self, sid: int) -> None:
        """Mid-session: recommend as soon as a habit is clear (background thread; never blocks capture)."""
        if self._live_busy:
            return
        self._live_busy = True
        import threading
        from PyObjCTools import AppHelper

        def work():
            try:
                from . import live_recs
                with connect(self.cfg.db_path) as conn:
                    found = live_recs.check(conn, sid)
                if found:
                    AppHelper.callAfter(lambda: self._show_live_rec(found))
            except Exception:
                log.exception("live recommendation check failed")
            finally:
                self._live_busy = False
        threading.Thread(target=work, daemon=True).start()

    def _background(self, st, now: float, just_finished: bool) -> None:
        """Background mode: keep a rolling session going; design buildable recs ahead (never installs)."""
        from . import background
        if int(now) % 5 == 0:
            self._bg = background.load(self.cfg.home)
        bg = self._bg
        if bg["background"] and st.state == "off" and not just_finished and onboarded(self.cfg):
            try:
                self.start_session(bg["chunk_minutes"])
            except RuntimeError:
                pass   # a terminal session holds the capture lock
        if bg["background_design"] and not self._design_busy and now - self._t_design >= background.DESIGN_EVERY_S:
            self._t_design = now
            self._maybe_prebuild(bg)

    def _maybe_prebuild(self, bg: dict) -> None:
        from . import background, credentials
        if not credentials.status(self.cfg.home)["connected"]:
            return
        with connect(self.cfg.db_path) as conn:
            if background.designs_today(conn) >= bg["design_per_day"]:
                return
            rec_id = background.next_to_design(conn)
        if rec_id is None:
            return
        self._design_busy = True
        import threading
        from PyObjCTools import AppHelper

        def work():
            try:
                res = background.prebuild(self.cfg, rec_id)
                log.info("designed ahead: rec %s → %s", rec_id, "ready" if res["ok"] else res["error"])
                if res["ok"]:
                    AppHelper.callAfter(lambda: self._show_prebuilt(res))
            except Exception:
                log.exception("background design failed")
            finally:
                self._design_busy = False
        threading.Thread(target=work, daemon=True).start()

    def _show_prebuilt(self, res: dict) -> None:
        try:
            rumps.notification("HELM built something for you", res["title"],
                               "It's designed and checked against your Mac. Review and approve it in one click.",
                               data={"open": "recs"})
        except Exception:
            pass
        self.emit("prebuilt", {"title": res["title"]})
        self.emit("recs_changed", {})

    def _show_live_rec(self, found: dict) -> None:
        try:   # generic text: the notification never names sites, windows or files
            rumps.notification("HELM spotted something", "", found["notify"] + " Click to see it.",
                               data={"open": "recs"})
        except Exception:
            log.info("live rec: %s", found["title"])
        self.emit("live_rec", found)
        self.emit("recs_changed", {})

    def _maybe_auto_refresh(self, now: float) -> None:
        """Technique library auto-refresh: only when enabled, due, and role+apps unchanged since approval."""
        days = self.cfg.techniques_refresh_days
        if not days or now - self._t_auto_refresh_check < 600:
            return
        self._t_auto_refresh_check = now
        import threading
        from . import techniques as tq
        from .profile import load_profile
        last = tq.last_refresh(self.cfg.home)
        approved = self.cfg.home / "techniques" / "approved_payload"
        if (last and now - last["ts"] < days * 86400) or not approved.exists() or not self.cfg.profile_path.exists():
            return
        prof = load_profile(self.cfg.profile_path)
        if approved.read_text().strip() != tq.approval_key(prof):
            return
        payload = tq.refresh_payload(prof, tq.load_library(self.cfg.home))
        threading.Thread(target=lambda: tq.refresh(self.cfg.home, payload, lambda pl: tq.call_refresh(
            pl, model=self.cfg.consultant_model, effort=self.cfg.consultant_effort,
            max_searches=self.cfg.consultant_max_searches, env_file=self.cfg.home / ".env")), daemon=True).start()

    def on_quit(self, _):
        self.runner.stop()
        if self.lock.fh:
            with connect(self.cfg.db_path) as conn:
                if read_state(conn).state != "off":
                    state.pause(conn, "interrupted")   # quitting mid-session pauses it (resumable)
        if self.folders:
            self.folders.stop()
        if self.sampler:
            self.sampler.save_diagnostics()
        rumps.quit_application()


_APP: "HelmApp | None" = None


@rumps.notifications
def _notification_clicked(info) -> None:
    """Clicking a HELM notification opens the window (on the recommendations page if asked)."""
    if _APP is not None:
        route = (info or {}).get("open") if hasattr(info, "get") else None
        _APP.open_window(route)


def run() -> None:
    cfg = load_config()
    _setup_logging(cfg)
    _lock = _single_instance_lock()  # noqa: F841
    NSApplication.sharedApplication().setActivationPolicy_(1)  # menu bar only until the window opens
    global _APP
    _APP = HelmApp(cfg)
    _APP.run()
