"""The HELM app's API: everything the window can do, in one place.

The page calls `helm.call(method, args)`; `Api.dispatch` runs the method (slow ones
on a worker thread) and the result comes back as a resolved promise. Background
changes (session progress, a finished consult, an automation run, setup progress)
are pushed to the page with `emit(event, data)`.

Every method reuses the same modules the CLI uses: no separate logic for the UI.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import yaml

from . import (agent_context, background, code_export, consultant, credentials, fs_audit, learning, maintenance, memory, privacy, state,
               system_profile as sp)
from .db import connect, read_state
from .profile import Profile, ensure_profile, load_profile

log = logging.getLogger("helm")

ROLES = [
    {"key": "teacher", "label": "Teacher or educator", "icon": "🍎"},
    {"key": "professional", "label": "Professional", "icon": "💼"},
    {"key": "smb", "label": "Small business owner", "icon": "🏪"},
    {"key": "student", "label": "Student", "icon": "🎓"},
    {"key": "creator", "label": "Creator", "icon": "🎨"},
    {"key": "other", "label": "Something else", "icon": "✨"},
]
SLOW = {"run_audit", "consult_send", "claude_save_key", "techniques_refresh", "list_apps", "memory_list", "memory_forget"}


def _pretty(spec: str) -> str:
    sym = {"ctrl": "⌃", "control": "⌃", "option": "⌥", "alt": "⌥", "shift": "⇧", "cmd": "⌘", "command": "⌘"}
    *mods, key = [p.strip().lower() for p in spec.split("+")]
    return "".join(sym.get(m, m) for m in mods) + key.upper()


def _onboard_path(cfg) -> Path:
    return cfg.home / "onboarding.json"


class Api:
    def __init__(self, cfg, emit: Callable[[str, dict], None],
                 resolve: Callable[[int, dict], None], app=None):
        self.cfg, self.emit, self.resolve, self.app = cfg, emit, resolve, app
        self.flow = None
        self._icons: dict[str, str] = {}

    # ---- plumbing ------------------------------------------------------------------
    def dispatch(self, call_id: int, method: str, args: dict) -> None:
        fn = getattr(self, f"m_{method}", None)
        if fn is None:
            return self.resolve(call_id, {"ok": False, "error": f"unknown method {method}"})
        if not isinstance(args, dict):  # never let a malformed message become **str
            args = {}

        def run():
            try:
                self.resolve(call_id, {"ok": True, "result": fn(**(args or {}))})
            except Exception as e:
                log.exception("api %s failed", method)
                from .errors import friendly
                f = friendly(e)
                plain = isinstance(e, (RuntimeError, ValueError, KeyError)) and not hasattr(e, "kind") \
                    and type(e).__name__ in ("RuntimeError", "ValueError", "KeyError")
                # our own RuntimeErrors are already written for people; everything else gets translated
                msg = str(e).strip("'") if plain else f"{f['title']}. {f['message']}"
                self.resolve(call_id, {"ok": False, "error": msg[:400], "detail": f["detail"][:1500]})
        if method in SLOW:
            threading.Thread(target=run, name=f"api-{method}", daemon=True).start()
        else:
            run()

    # ---- app state -----------------------------------------------------------------
    def m_get_state(self) -> dict:
        ob = {}
        p = _onboard_path(self.cfg)
        if p.exists():
            ob = json.loads(p.read_text(encoding="utf-8"))
        prof = load_profile(self.cfg.profile_path) if self.cfg.profile_path.exists() else None
        with connect(self.cfg.db_path) as conn:
            saved_total = learning.time_saved(conn)
            saved_week = learning.time_saved(conn, since=time.time() - 7 * 86400)
            pending = conn.execute("SELECT COUNT(*) FROM recommendations WHERE status IN ('pending','shown')").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM automations WHERE status='active'").fetchone()[0]
        return {"onboarded": bool(ob.get("done")), "onboarding": ob,
                "profile": prof.model_dump() if prof else None, "status": self.status(),
                "saved": {"total": learning.fmt_duration(saved_total), "week": learning.fmt_duration(saved_week),
                          "total_s": saved_total},
                "counts": {"recs": pending, "automations": active},
                "session_minutes": self.cfg.session_minutes, "quick_minutes": self.cfg.test_session_minutes,
                "roles": ROLES, "hotkey": self.cfg.hotkey, "hotkey_pretty": _pretty(self.cfg.hotkey),
                "claude": credentials.status(self.cfg.home)}

    def status(self) -> dict:
        with connect(self.cfg.db_path) as conn:
            st = read_state(conn)
            left = state.session_remaining(conn)
            row = conn.execute("SELECT * FROM sessions WHERE id=?", (st.session_id,)).fetchone() if st.session_id else None
            last = conn.execute("SELECT id, ended_at, end_reason, planned_minutes FROM sessions "
                                "WHERE ended_at IS NOT NULL AND planned_minutes > 0 ORDER BY id DESC LIMIT 1").fetchone()
        out = {"state": st.state, "pause_reason": st.pause_reason, "blocked_by": st.blocked_by,
               "session_id": st.session_id, "remaining_s": left,
               "target_s": row["target_active_seconds"] if row else None,
               "active_s": row["active_seconds"] if row else None,
               "last_session": dict(last) if last else None,
               "background": background.load(self.cfg.home)}
        return out

    # ---- background mode ---------------------------------------------------------------
    def m_settings_set(self, **changes) -> dict:
        if changes.get("background_design") and not credentials.status(self.cfg.home)["connected"]:
            raise ValueError("Connect Claude first (Privacy & settings → Claude): designing ahead uses it.")
        out = background.save(self.cfg.home, **changes)
        if "background" in changes and not changes["background"]:
            with connect(self.cfg.db_path) as conn:   # turning it off ends the rolling session now
                if read_state(conn).state != "off":
                    state.stop(conn, reason="stopped")
        return out

    # ---- onboarding ----------------------------------------------------------------
    def m_list_apps(self) -> list[dict]:
        names = sp.installed_apps()
        return [{"name": n, "icon": self._icon(n)} for n in names]

    def _icon(self, name: str) -> Optional[str]:
        if name in self._icons:
            return self._icons[name]
        uri = None
        try:
            from AppKit import (NSBitmapImageFileTypePNG, NSBitmapImageRep, NSCompositingOperationCopy,
                                NSDeviceRGBColorSpace, NSGraphicsContext, NSMakeRect, NSWorkspace, NSZeroRect)
            path = next((str(Path(d).expanduser() / f"{name}.app") for d in sp.APP_DIRS
                         if (Path(d).expanduser() / f"{name}.app").exists()), None)
            if path:
                img = NSWorkspace.sharedWorkspace().iconForFile_(path)
                px = 64  # draw into a real 64×64 bitmap (iconForFile carries reps up to 1024px)
                rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
                    None, px, px, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
                NSGraphicsContext.saveGraphicsState()
                NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
                img.drawInRect_fromRect_operation_fraction_(NSMakeRect(0, 0, px, px), NSZeroRect,
                                                            NSCompositingOperationCopy, 1.0)
                NSGraphicsContext.restoreGraphicsState()
                png = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
                uri = "data:image/png;base64," + base64.b64encode(bytes(png)).decode()
        except Exception:
            uri = None
        self._icons[name] = uri
        return uri

    def m_save_profile(self, role_key: str, role_detail: str = "", apps: list | None = None) -> dict:
        label = next((r["label"] for r in ROLES if r["key"] == role_key), "Something else")
        role = label + (f": {role_detail.strip()}" if role_detail.strip() else "")
        ensure_profile(self.cfg.profile_path)
        prof = load_profile(self.cfg.profile_path)
        prof = prof.model_copy(update={"role": role[:500], "apps": (apps or prof.apps)[:40]})
        Profile.model_validate(prof.model_dump())
        data = yaml.safe_load(self.cfg.profile_path.read_text(encoding="utf-8")) or {}
        data.update({"role": prof.role, "apps": prof.apps})
        header = "# HELM work profile (edited in the app or by hand). Only this file goes to the consultant.\n"
        self.cfg.profile_path.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                                         encoding="utf-8")
        self._onboard_update(role_key=role_key, step="apps_done")
        return prof.model_dump()

    def _onboard_update(self, **kv) -> dict:
        p = _onboard_path(self.cfg)
        ob = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        ob.update(kv)
        p.write_text(json.dumps(ob), encoding="utf-8")
        return ob

    def m_run_audit(self) -> dict:
        """The initial audit (with the user's permission): this Mac + its folders.
        Stored as a zero-minute 'audit' session so its findings become first recommendations."""
        from .cli import analyze_and_save
        prof = sp.load(self.cfg.home, refresh=True)
        audit = fs_audit.audit(Path.home())
        now = time.time()
        with connect(self.cfg.db_path) as conn:
            sid = conn.execute("INSERT INTO sessions (started_at, planned_minutes, ends_at, ended_at, end_reason,"
                               " target_active_seconds) VALUES (?, 0, ?, ?, 'audit', 0)", (now, now, now)).lastrowid
            fs_audit.save(conn, sid, audit)
            analyze_and_save(conn, sid)
            recs = conn.execute("SELECT COUNT(*) FROM recommendations r JOIN detections d ON d.id=r.detection_id "
                                "WHERE d.session_id=?", (sid,)).fetchone()[0]
        view = fs_audit.cloud_view(audit, share_folder_names=True)  # shown only to you, locally
        self._onboard_update(audit_session=sid, step="audit_done")
        folders = {}
        for root, v in view.items():
            if not v.get("available", True):
                folders[root] = {"available": False}
                continue
            folders[root] = {"files": v["files"], "loose": v["top_level_files"], "old": (v.get("age") or {}).get(">90d", 0),
                             "screenshots": v["screenshots"], "installers": v["installers"],
                             "duplicates": v["duplicate_like"], "size_mb": v["size_mb"],
                             "top_types": list((v.get("by_type") or {}).items())[:4],
                             "subfolders": [s.get("name") for s in v.get("subfolders", [])][:8]}
        return {"mac": {"chip": prof.get("chip"), "ram_gb": prof.get("ram_gb"), "macos": prof.get("macos"),
                        "free_disk_gb": prof.get("free_disk_gb"), "browser": prof.get("default_browser"),
                        "apps": len(prof.get("apps", [])), "tools": [k for k, v in prof.get("tools", {}).items() if v]},
                "folders": folders, "first_recs": recs}

    def m_finish_onboarding(self) -> dict:
        return self._onboard_update(done=True, finished_at=time.time())

    def m_reset_onboarding(self) -> dict:
        p = _onboard_path(self.cfg)
        if p.exists():
            p.unlink()
        return {}

    # ---- sessions --------------------------------------------------------------------
    def m_start_session(self, minutes: int) -> dict:
        if self.app is None:
            raise RuntimeError("sessions run inside the HELM app")
        self.app.start_session(int(minutes))
        return self.status()

    def m_pause(self) -> dict:
        self.app.toggle_pause("user")
        return self.status()

    def m_resume(self) -> dict:
        self.app.toggle_pause("user")
        return self.status()

    def m_stop(self) -> dict:
        if background.load(self.cfg.home)["background"]:
            background.save(self.cfg.home, background=False)   # Stop means stop: no auto-restart
        with connect(self.cfg.db_path) as conn:
            state.stop(conn, reason="stopped")
        return self.status()

    # ---- recommendations ---------------------------------------------------------------
    def m_list_recs(self, include_decided: bool = False) -> list[dict]:
        where = "" if include_decided else "WHERE r.status IN ('pending','shown')"
        out = []
        with connect(self.cfg.db_path) as conn:
            for r in conn.execute(f"""SELECT r.*, s.end_reason FROM recommendations r
                                      LEFT JOIN detections d ON d.id = r.detection_id
                                      LEFT JOIN sessions s ON s.id = d.session_id
                                      {where} ORDER BY r.status IN ('pending','shown') DESC, r.score DESC LIMIT 200"""):
                d = json.loads(r["details"] or "{}")
                out.append({"id": r["id"], "status": r["status"], "source": r["source"], "title": d.get("title"),
                            "why": d.get("why_for_you"), "what": d.get("what_it_is"),
                            "evidence": d.get("evidence"), "observed": d.get("based_on") == "observed_session",
                            "from_audit": r["end_reason"] == "audit",
                            "minutes_per_week": d.get("minutes_saved_per_week"), "setup_minutes": d.get("setup_minutes"),
                            "cost": d.get("cost"), "leaves_mac": d.get("data_leaves_mac"),
                            "steps": d.get("setup_steps", []), "sources": d.get("sources", []),
                            "technique": d.get("technique"), "generator": d.get("generator", "claude"),
                            "live": d.get("generator") == "live",
                            "prebuilt": bool(d.get("prebuilt")) and not d.get("prebuilt_problems"), "category": d.get("category") or "other",
                            "score": r["score"], "created_at": r["created_at"],
                            "helm_builds": bool(d.get("helm_can_set_up")) or d.get("category") == "automation"
                                           or d.get("generator") in ("local", "live", "audit")})
        return out

    def m_decide(self, rec_id: int, decision: str, not_useful: bool = False, note: str = "") -> dict:
        with connect(self.cfg.db_path) as conn:
            consultant.decide(conn, rec_id, decision, note=note or None, not_useful=not_useful)
            memory.remember_async(self.cfg, memory.decision_text(conn, rec_id, decision, note or None, not_useful),
                                  "decision")
        return {"ok": True}

    # ---- consult (cloud recommendations for the last session) ---------------------------
    def _consult_inputs(self):
        with connect(self.cfg.db_path) as conn:
            row = conn.execute("SELECT * FROM sessions WHERE ended_at IS NOT NULL AND planned_minutes > 0 "
                               "ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                raise RuntimeError("Run a session first: HELM needs to see how you work.")
            ctx = agent_context.build(conn, row["id"])
            ensure_profile(self.cfg.profile_path)
            prof = load_profile(self.cfg.profile_path)
            mems = memory.recall(conn, memory.get_backend(self.cfg),
                                 f"{prof.role} preferences, rejected and approved recommendations")
            payload, refs = consultant.prepare(conn, prof, ctx, self.cfg.home, memories=mems)
        return row["id"], payload, refs

    def m_consult_preview(self) -> dict:
        sid, payload, _ = self._consult_inputs()
        return {"session_id": sid, "payload": payload, "model": self.cfg.consultant_model}

    def m_consult_send(self) -> dict:
        sid, payload, refs = self._consult_inputs()
        call = lambda pl: consultant.call_claude(
            pl, model=self.cfg.consultant_model, effort=self.cfg.consultant_effort,
            max_searches=self.cfg.consultant_max_searches, env_file=self.cfg.home / ".env",
            require_observed=True, ref_set=refs)
        with connect(self.cfg.db_path) as conn:
            ids = consultant.run_consult(conn, payload, self.cfg.consultant_model, call, session_id=sid, ref_set=refs)
        self.emit("recs_changed", {})
        return {"added": len(ids)}

    # ---- set it up (inside the window) ---------------------------------------------------
    def m_setup_open(self, rec_id: Optional[int] = None, request_text: Optional[str] = None) -> dict:
        from .setup_flow import SetupFlow
        self.flow = SetupFlow(self.cfg, rec_id, lambda s: self.emit("setup", s), request_text=request_text,
                              live=lambda d: self.emit("setup_live", d))
        self.flow.open()
        return {}

    def m_setup_current(self) -> dict:
        """The in-progress setup (if any), e.g. after the window was closed and reopened."""
        f = self.flow
        st = getattr(f, "last_state", None) if f is not None else None
        if not st or st.get("screen") in ("undone",) or getattr(f, "closed", False):
            return {}
        return st

    def m_setup_action(self, action: str, data: dict | None = None) -> dict:
        f, data = self.flow, data or {}
        if f is None:
            raise RuntimeError("no setup in progress")
        if action == "build":
            f.build()
        elif action == "inputs":
            f.answer_inputs(dict(data.get("answers") or {}))
        elif action == "install":
            f.install(bool(data.get("allow_system")))
            self.emit("automations_changed", {})
            self.emit("recs_changed", {})
        elif action == "try":
            import subprocess
            f.try_it(lambda paths: [subprocess.run(["open", str(p)]) for p in paths if p.mkdir(parents=True, exist_ok=True) or True])
        elif action == "retry":
            f.retry()
        elif action == "step_done":
            f.step_done(int(data["index"]))
        elif action == "step_retry":
            f.step_retry(int(data["index"]))
        elif action == "step_skip":
            f.step_skip(int(data["index"]))
        elif action == "terminal_again":
            f.open_terminal_again(int(data["index"]))
        elif action == "apply_fix":
            f.apply_fix(int(data["index"]))
        elif action == "terminal_instead":
            f.run_in_terminal_instead(int(data["index"]))
        elif action == "undo":
            f.undo()
            self.emit("automations_changed", {})
        elif action == "close":
            self.flow = None
        return {}

    # ---- automations ---------------------------------------------------------------------
    def m_list_automations(self) -> list[dict]:
        from .automations import spec_of
        out = []
        with connect(self.cfg.db_path) as conn:
            for a in conn.execute("""SELECT a.*, COUNT(r.id) AS runs, COALESCE(SUM(r.saved_seconds),0) AS saved,
                                            MAX(r.started_at) AS last_run
                                     FROM automations a LEFT JOIN automation_runs r ON r.automation_id=a.id
                                     WHERE a.status != 'replaced' GROUP BY a.id ORDER BY a.status='active' DESC, a.id DESC"""):
                try:
                    trig = spec_of(a).trigger.type
                except Exception:
                    trig = "manual"
                try:
                    where = code_export.where(a["id"], spec_of(a))
                except Exception:
                    where = None
                out.append({"id": a["id"], "title": a["title"], "status": a["status"], "reason": a["status_reason"],
                            "trigger": trig, "runs": a["runs"], "saved": learning.fmt_duration(a["saved"]),
                            "last_run": a["last_run"], "version": a["version"], "where": where})
            props = [dict(p) for p in conn.execute("SELECT * FROM automation_proposals WHERE status='pending'")]
        return {"automations": out, "proposals": props}

    def m_automation_action(self, automation_id: int, action: str) -> dict:
        from . import automations as am
        with connect(self.cfg.db_path) as conn:
            title = conn.execute("SELECT title FROM automations WHERE id=?", (automation_id,)).fetchone()[0]
            if action == "run":
                rid = am.execute(conn, automation_id, "manual")
                res = am.describe_run(conn, rid)[1] if rid else "Nothing to do right now."
            elif action == "off":
                am.turn_off(conn, automation_id)
                memory.remember_async(self.cfg, f"User turned off the automation “{title}” themselves.", "turn_off")
                res = "Turned off."
            elif action == "reenable":
                learning.reenable(conn, automation_id, am.HelmExecutor(conn))
                res = "Back on."
            elif action == "undo_moves":
                back, skipped = am.undo_moves(conn, automation_id)
                res = f"Moved {back} file(s) back" + (f" ({skipped} skipped)" if skipped else "") + "."
            elif action == "undo_all":
                from .setup_flow import undo_summary
                r = am.undo_everything(conn, automation_id)
                memory.remember_async(self.cfg, f"User undid everything the automation “{title}” did.", "undo")
                res = undo_summary(r)
            else:
                raise ValueError(action)
        return {"message": res}

    # ---- activity ------------------------------------------------------------------------
    def m_activity(self, session_id: Optional[int] = None) -> dict:
        from .summary import timeline
        with connect(self.cfg.db_path) as conn:
            sessions = [dict(r) for r in conn.execute(
                "SELECT id, started_at, ended_at, planned_minutes, active_seconds, end_reason FROM sessions "
                "WHERE planned_minutes > 0 ORDER BY id DESC LIMIT 20")]
            sid = session_id or (sessions[0]["id"] if sessions else None)
            if sid is None:
                return {"sessions": [], "summary": None, "timeline": []}
            ctx = agent_context.build(conn, sid)
            pats = [dict(p) for p in ctx.patterns]
            return {"sessions": sessions, "session_id": sid, "summary": ctx.summary, "patterns": pats,
                    "timeline": timeline(conn, sid)[-400:]}

    # ---- privacy, memory, knowledge --------------------------------------------------------
    def m_privacy(self) -> dict:
        nw = yaml.safe_load(self.cfg.never_watch_path.read_text()) if self.cfg.never_watch_path.exists() else {}
        return {"yours": {k: (nw or {}).get(k) or [] for k in ("apps", "domains", "keywords")},
                "builtin": {"apps": sorted(privacy.DEFAULT_APPS)[:30], "domains": sorted(privacy.DEFAULT_DOMAINS)[:40]},
                "retention_hours": self.cfg.retention_hours, "share_folder_names": self.cfg.share_folder_names,
                "permissions": sp.permissions(Path.home())}

    # ---- Claude connection (your own API key, kept in ~/helm/.env) ---------------------------
    def m_claude_status(self) -> dict:
        return credentials.status(self.cfg.home)

    def m_claude_save_key(self, key: str) -> dict:
        return credentials.save(self.cfg.home, key)

    def m_claude_remove_key(self) -> dict:
        return credentials.remove(self.cfg.home)

    def m_where(self) -> dict:
        return code_export.helm_source()

    def m_reveal(self, target: str, how: str = "finder") -> dict:
        """Show code in Finder or the editor. Paths are computed here; the page can't pass one."""
        import shutil
        import subprocess
        from .automations import spec_of
        if target.startswith("automation:"):
            aid = int(target.split(":", 1)[1])
            with connect(self.cfg.db_path) as conn:
                row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
            spec = spec_of(row)
            folder = code_export.folder_for(aid, spec.title)
            if not folder.exists():
                code_export.export(aid, spec, note="Exported on request")
        elif target == "helm_source":
            folder = Path(code_export.helm_source()["repo_abs"])
        elif target == "data":
            folder = self.cfg.data_dir
        else:
            raise ValueError(target)
        if how == "editor":
            if shutil.which("code"):
                subprocess.run(["code", str(folder)], check=False)
            elif (Path("/Applications/Visual Studio Code.app")).exists():
                subprocess.run(["open", "-a", "Visual Studio Code", str(folder)], check=False)
            else:
                readme = folder / "README.md"
                subprocess.run(["open", "-t", str(readme if readme.exists() else folder)], check=False)
        else:
            subprocess.run(["open", str(folder)], check=False)
        return {"path": str(folder)}

    def m_open_url(self, which: str) -> dict:
        """Open a fixed, known page in the browser (never an arbitrary URL from the page)."""
        import subprocess
        urls = {"anthropic_keys": "https://console.anthropic.com/settings/keys"}
        subprocess.run(["open", urls[which]])
        return {}

    def m_open_permission(self, which: str) -> dict:
        """Open the right System Settings pane (and, for Accessibility, macOS's own prompt)."""
        import subprocess
        panes = {"accessibility": "Privacy_Accessibility", "files_downloads": "Privacy_FilesAndFolders",
                 "files_desktop": "Privacy_FilesAndFolders", "files_documents": "Privacy_FilesAndFolders"}
        if which == "accessibility":
            try:
                from . import macos
                macos.request_accessibility_prompt()
            except Exception:
                pass
        subprocess.run(["open", f"x-apple.systempreferences:com.apple.preference.security?{panes.get(which, 'Privacy')}"])
        return {}

    def m_never_watch(self, op: str, kind: str, value: str) -> dict:
        kind = {"app": "apps", "domain": "domains", "keyword": "keywords"}.get(kind, kind)
        if op == "add":
            privacy.add_entry(self.cfg.never_watch_path, kind, value.strip())
        else:
            privacy.remove_entry(self.cfg.never_watch_path, kind, value)
        if self.app:
            self.app.reload_never_watch()
        return self.m_privacy()

    def m_purge(self) -> dict:
        if self.app:
            self.app.before_purge()
        removed = maintenance.purge_everything(self.cfg)
        try:
            memory.get_backend(self.cfg).wipe()
        except Exception:
            pass
        memory._backend_cache.clear()
        return {"removed": len(removed)}

    def m_memory_list(self) -> dict:
        with connect(self.cfg.db_path) as conn:
            f = memory.facts(conn)
        try:
            learned = memory.get_backend(self.cfg).all()
        except Exception:
            learned = []
        return {"backend": self.cfg.memory_backend, "learned": learned, "facts": f}

    def m_memory_forget(self) -> dict:
        memory.get_backend(self.cfg).wipe()
        return self.m_memory_list()

    def m_techniques_refresh_preview(self) -> dict:
        from . import techniques as tq
        ensure_profile(self.cfg.profile_path)
        return {"payload": tq.refresh_payload(load_profile(self.cfg.profile_path), tq.load_library(self.cfg.home)),
                "count": len(tq.load_library(self.cfg.home))}

    def m_techniques_refresh(self) -> dict:
        from . import techniques as tq
        prof = load_profile(self.cfg.profile_path)
        payload = tq.refresh_payload(prof, tq.load_library(self.cfg.home))
        (self.cfg.home / "techniques").mkdir(parents=True, exist_ok=True)
        (self.cfg.home / "techniques" / "approved_payload").write_text(tq.approval_key(prof))
        res = tq.refresh(self.cfg.home, payload, lambda pl: tq.call_refresh(
            pl, model=self.cfg.consultant_model, effort=self.cfg.consultant_effort,
            max_searches=self.cfg.consultant_max_searches, env_file=self.cfg.home / ".env"))
        return {"added": [t.title for t in res["added"]], "invalid": res["invalid"]}
