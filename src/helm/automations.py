"""Automations: spec (data) → verify (fits this Mac?) → plan (dry run) → install → run → undo.

    AutomationSpec  = title + trigger + steps (each a vetted action from actions.py)
    verify(spec, system profile)  → list of problems; any problem blocks install
    plan(spec)                    → plain-English preview of exactly what will happen
    install(...)                  → one-time part + rule switched on (needs your approval upstream)
    Runner.tick()                 → while HELM is open: file rules + daily triggers
    run_now / turn_off / undo_moves

Every run is recorded via learning.record_run (time saved, auto-revert).
Every file move is logged in automation_moves and can be moved back.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import actions as A
from . import learning
from .db import audit


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Trigger(_M):
    type: Literal["manual", "file_appears", "daily", "once"]   # once = a one-time setup, runs at install
    at: Optional[str] = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # daily HH:MM

    @model_validator(mode="after")
    def _daily(self):
        if self.type == "daily" and not self.at:
            raise ValueError("daily trigger needs at=HH:MM")
        return self


StepT = Annotated[A.Step, Field(discriminator="action")]


class AutomationSpec(_M):
    title: str = Field(min_length=3, max_length=100)
    description: str = Field(default="", max_length=500)
    trigger: Trigger
    steps: list[StepT] = Field(min_length=1, max_length=8)
    baseline_seconds_per_run: float = Field(default=30, ge=0, le=36000)  # manual time this replaces, per run/file
    built_by: Literal["claude", "template", "user"] = "claude"

    @model_validator(mode="after")
    def _coherent(self):
        kinds = {s.action for s in self.steps}
        if self.trigger.type == "file_appears" and "move_files_rule" not in kinds:
            raise ValueError("a file_appears trigger needs a move_files_rule step")
        if self.trigger.type in ("file_appears", "daily") and kinds <= {"manual"}:
            raise ValueError("an automatic trigger can't run only manual steps")
        if self.trigger.type in ("file_appears", "daily") and kinds <= {"manual", "calendar_block"}:
            raise ValueError("a calendar block is created once; use a manual or once trigger for it")
        if kinds & {"run_in_terminal"} and self.trigger.type != "once":
            raise ValueError("steps that need you in Terminal belong in a one-time setup (trigger once)")
        return self


# ---- verify against this Mac --------------------------------------------------------

def _app_path(name: str) -> Optional[str]:
    from .system_profile import APP_DIRS
    for d in APP_DIRS:
        p = Path(d).expanduser() / f"{name}.app"
        if p.exists():
            return str(p).replace(str(Path.home()), "~")
    return None


_DAYNAMES = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat", "SU": "Sun"}


def _days(days: list[str]) -> str:
    order = list(_DAYNAMES)
    ds = sorted(days, key=order.index)
    if ds == order[:5]:
        return "every weekday"
    if ds == order:
        return "every day"
    return ", ".join(_DAYNAMES[d] for d in ds)


def checks(spec: AutomationSpec, prof: dict) -> list[dict]:
    """Every fit/safety check, itemized: {label, detail, ok, blocking}. Shown live while checking."""
    out: list[dict] = []
    add = lambda label, ok, detail="", blocking=True: out.append(
        {"label": label, "ok": bool(ok), "detail": detail, "blocking": blocking})
    apps = {a.lower() for a in prof.get("apps", [])}
    for i, s in enumerate(spec.steps, 1):
        tag = f"Step {i}"
        if s.action == "open_apps":
            for a in s.apps:
                path = _app_path(a)
                add(f"{tag}: {a} is installed", a.lower() in apps or path, path or "not found in /Applications")
        elif s.action == "open_urls":
            if s.browser:
                add(f"{tag}: {s.browser} is installed", s.browser.lower() in apps, _app_path(s.browser) or "not found")
            add(f"{tag}: links are secure (https)", all(u.startswith("https://") for u in s.urls), ", ".join(s.urls))
        elif s.action == "run_shortcut":
            add(f"{tag}: Shortcuts is available", prof.get("tools", {}).get("shortcuts"), "")
            add(f"{tag}: Shortcut “{s.name}” exists", s.name in prof.get("shortcuts", []),
                "found" if s.name in prof.get("shortcuts", []) else "create it first, or use a guided step")
        elif s.action == "shell_alias":
            add(f"{tag}: your shell is zsh", prof.get("shell") == "zsh", prof.get("shell") or "unknown")
        elif s.action == "move_files_rule":
            try:
                src = A.safe_dir(s.source, must_exist=True)
                add(f"{tag}: ~/{s.source} exists", True, str(src).replace(str(Path.home()), "~"))
            except A.ActionError as e:
                add(f"{tag}: ~/{s.source} exists", False, str(e))
            try:
                d = A.safe_dir(s.dest)
                add(f"{tag}: ~/{s.dest} is a safe destination (inside your home, not a system folder)",
                    not (d.exists() and not d.is_dir()), "will be created" if not d.exists() else "exists")
            except A.ActionError as e:
                add(f"{tag}: destination allowed", False, str(e))
            root = s.source.split("/")[0].lower()
            perm = prof.get("permissions", {}).get(f"files_{root}")
            add(f"{tag}: HELM can access ~/{s.source.split('/')[0]}", perm is not False,
                "granted" if perm else ("not granted (macOS Files & Folders)" if perm is False else "unknown"))
        elif s.action in ("reminder", "calendar_block", "create_note"):
            app = {"reminder": "Reminders", "calendar_block": "Calendar", "create_note": "Notes"}[s.action]
            path = _app_path(app) or (f"/System/Applications/{app}.app"
                                      if Path(f"/System/Applications/{app}.app").exists() else None)
            add(f"{tag}: {app} is on this Mac", app.lower() in apps or path, path or "not found")
            add(f"{tag}: HELM may control {app}", True, "macOS asks you once the first time (Automation permission)",
                blocking=False)
            if s.action == "calendar_block":
                add(f"{tag}: repeats {_days(s.days)} at {s.start} for {s.minutes} min", True,
                    "one repeating event, removed when you turn this off or undo", blocking=False)
            else:
                add(f"{tag}: anything it creates can be removed", True, "one-click undo deletes it", blocking=False)
        elif s.action == "quit_apps":
            for a in s.apps:
                path = _app_path(a)
                add(f"{tag}: {a} is installed", a.lower() in apps or path, path or "not found in /Applications")
            add(f"{tag}: quits politely", True, "apps not running are left alone; unsaved work asks you first",
                blocking=False)
        elif s.action == "open_folder":
            try:
                f = A.safe_dir(s.folder, must_exist=True)
                add(f"{tag}: ~/{s.folder} exists", True, str(f).replace(str(Path.home()), "~"))
            except A.ActionError as e:
                add(f"{tag}: ~/{s.folder} exists", False, str(e))
        elif s.action == "notify":
            add(f"{tag}: notifications", True, "shows as a macOS notification", blocking=False)
        elif s.action == "manual":
            add(f"{tag}: HELM can confirm you did it" if s.verify else f"{tag}: you do this one", True,
                s.verify.code[:120] if s.verify else "nothing a program can check: HELM takes your word for it",
                blocking=False)
        elif s.action in ("script", "run_in_terminal"):
            from . import scripts as SC
            code = s.code if s.action == "script" else s.command
            blocks, flags = SC.lint(code)
            add(f"{tag}: safety scan ({len(SC.BLOCK)} rules: sudo, curl|sh, Keychain, secrets…)", not blocks,
                "blocked: " + "; ".join(blocks) if blocks else "nothing dangerous found")
            if flags:
                add(f"{tag}: system changes found", True, "; ".join(flags) + " (needs your OK)", blocking=False)
            if s.action == "script":
                ub = SC.lint(s.undo_code)[0]
                add(f"{tag}: undo script safety scan", not ub, "; ".join(ub) or "ok")
                for w in s.perms.writes:
                    try:
                        rp = SC.resolve_write_path(w)
                        add(f"{tag}: may write {str(rp).replace(str(Path.home()), '~')}", True,
                            "system folder (needs your OK)" if SC.is_system_path(rp) else "inside your home")
                    except SC.ScriptError as e:
                        add(f"{tag}: write access to {w}", False, str(e))
                add(f"{tag}: internet access", True, ("on: " + (s.perms.network_why or "declared")) if s.perms.network else "off",
                    blocking=False)
                import shutil
                env_path = SC.clean_env(False)["PATH"]
                for prog in s.perms.programs:
                    found = shutil.which(prog, path=env_path)
                    add(f"{tag}: program `{prog}` available", True, found or "not installed yet (this setup may install it)",
                        blocking=False)
                if s.language == "python3":
                    add(f"{tag}: python3 available", prof.get("tools", {}).get("python3", True), "")
                add(f"{tag}: has a check proving it worked", s.verify is not None,
                    (s.verify.code[:120] if s.verify else "no verify check: HELM will judge the output"), blocking=False)
            elif s.verify:
                add(f"{tag}: HELM will confirm it afterwards", True, s.verify.code[:120], blocking=False)
    free = prof.get("free_disk_gb")
    if free is not None:
        add("Enough free disk", free >= 0.2, f"{free} GB free")
    return out


def verify(spec: AutomationSpec, prof: dict) -> list[str]:
    """Everything that would make this spec fail on THIS machine. Empty = OK."""
    return [f"{c['label']}: {c['detail']}" if c["detail"] else c["label"]
            for c in checks(spec, prof) if c["blocking"] and not c["ok"]]


# ---- plan (dry run) ------------------------------------------------------------------

@dataclass
class Plan:
    lines: list[str]
    system_changes: list[str] = field(default_factory=list)   # need their own explicit yes
    files_now: int = 0
    warnings: list[str] = field(default_factory=list)          # heads-ups before you approve
    scripts: list[dict] = field(default_factory=list)          # full code + permissions, shown before approval

    def text(self) -> str:
        out = "\n".join(f"  • {l}" for l in self.lines)
        if self.warnings:
            out += "\n  Heads-up:\n" + "\n".join(f"    ⚠ {w}" for w in self.warnings)
        if self.system_changes:
            out += "\n  System changes (need your separate OK):\n" + "\n".join(f"    ! {c}" for c in self.system_changes)
        return out


def _when(t: Trigger) -> str:
    return {"manual": "when you click Run", "file_appears": "whenever a matching file appears (while HELM is open)",
            "daily": f"every day at {t.at} (while HELM is open)", "once": "once, right now, as a one-time setup"}[t.type]


def _folder_words() -> dict[str, str]:
    """Existing folders under Documents/Desktop/Downloads (one level) → match words."""
    out = {}
    for root in ("Documents", "Desktop", "Downloads"):
        try:
            base = A.safe_dir(root, must_exist=True)
        except A.ActionError:
            continue
        for e in base.iterdir():
            if e.is_dir() and not e.name.startswith("."):
                w = e.name.lower()
                for word in {w, w.rstrip("s"), w[:-2] if w.endswith("es") else w}:
                    if len(word) >= 3:
                        out[word] = f"{root}/{e.name}"
    return out


def _misfile_warnings(files: list[Path], dest: str) -> list[str]:
    """Deterministic safety net: a file whose name points at a DIFFERENT existing folder."""
    words, out = _folder_words(), []
    dest_l = dest.lower()
    for f in files:
        name = f.name.lower()
        for word, folder in words.items():
            if word in name and folder.lower() != dest_l and not dest_l.startswith(folder.lower() + "/"):
                out.append(f"{f.name} looks like it belongs in {folder}, not {dest}")
                break
    return out[:10]


def plan(spec: AutomationSpec, now: Optional[float] = None) -> Plan:
    p = Plan(lines=[f"Runs {_when(spec.trigger)}."])
    for s in spec.steps:
        if s.action == "move_files_rule":
            m = s.match
            what = (", ".join(m.extensions) if m.extensions else "files") \
                + (" screenshots" if m.screenshots_only else "") + (" likely duplicates" if m.duplicates_only else "") \
                + (" with " + ", ".join(f"“{w}”" for w in m.name_contains[:-1])
                   + (" or " if len(m.name_contains) > 1 else "") + f"“{m.name_contains[-1]}” in the name"
                   if m.name_contains else "") \
                + (f" older than {m.older_than_days} days" if m.older_than_days else "")
            p.lines.append(f"Move {what} from ~/{s.source} to ~/{s.dest} (never overwrites, never deletes; undoable).")
            if s.existing:
                try:
                    files = A.candidates(s, now, stable=False)
                except A.ActionError:
                    files = []
                p.files_now += len(files)
                p.warnings += _misfile_warnings(files, s.dest)
                names = ", ".join(f.name for f in files[:5]) + (f", … (+{len(files) - 5})" if len(files) > 5 else "")
                p.lines.append(f"Right now that's {len(files)} file(s){': ' + names if files else ''}.")
        elif s.action == "open_apps":
            p.lines.append(f"Open {', '.join(s.apps)}.")
        elif s.action == "open_urls":
            p.lines.append(f"Open {len(s.urls)} page(s) in {s.browser or 'your browser'}: {', '.join(s.urls)}")
        elif s.action == "run_shortcut":
            p.lines.append(f"Run your Shortcut “{s.name}”.")
        elif s.action == "shell_alias":
            p.lines.append(f"Add terminal alias `{s.name}` → {s.command}  (in ~/{A.ALIAS_FILE})")
            if not A.zshrc_has_source():
                p.system_changes.append(f"add one line to ~/.zshrc: {A.SOURCE_LINE}")
        elif s.action == "manual":
            p.lines.append(f"You do: {s.instruction}")
        elif s.action in A.EVERYDAY:
            p.lines.append(describe_step(s) + {
                "reminder": " (undo deletes it)", "create_note": " (undo deletes it)",
                "calendar_block": " (removed when you turn this off or undo)",
                "quit_apps": " (apps that aren't running are left alone; unsaved work asks you first)"}.get(s.action, ""))
        elif s.action == "script":
            from . import scripts as SC
            _, flags = SC.lint(s.code)
            writes = []
            for w in s.perms.writes:
                try:
                    rp = SC.resolve_write_path(w)
                    writes.append(str(rp).replace(str(SC._home()), "~"))
                    if SC.is_system_path(rp):
                        p.system_changes.append(f"lets a script write to {rp}")
                except SC.ScriptError:
                    writes.append(f"{w} (not allowed)")
            p.lines.append(f"Run a {s.language} script HELM wrote: {s.purpose}")
            p.system_changes += [f"script: {f}" for f in flags]
            p.scripts.append({"purpose": s.purpose, "language": s.language, "code": s.code, "undo_code": s.undo_code,
                              "writes": writes, "network": s.perms.network, "network_why": s.perms.network_why,
                              "programs": s.perms.programs, "flags": flags})
        elif s.action == "run_in_terminal":
            p.lines.append(f"Opens Terminal for you: {s.purpose}" + (" (HELM checks it worked afterwards)" if s.verify else ""))
            p.scripts.append({"purpose": s.purpose, "language": "zsh", "code": s.command, "undo_code": "",
                              "writes": ["(runs in front of you, in Terminal)"], "network": True, "network_why": "",
                              "programs": [], "flags": [], "interactive": True})
    p.system_changes = list(dict.fromkeys(p.system_changes))
    return p


def describe_step(s) -> str:
    """One plain-English line for an everyday step."""
    if s.action == "reminder":
        return (f"Add a reminder “{s.title}”" + (f" to your “{s.list_name}” list" if s.list_name else "")
                + (f", due {s.due_at}" if s.due_at else ""))
    if s.action == "calendar_block":
        h, m = map(int, s.start.split(":"))
        end = (h * 60 + m + s.minutes) % (24 * 60)
        return (f"Block “{s.title}” in {('your “' + s.calendar + '” calendar') if s.calendar else 'Calendar'}: "
                f"{_days(s.days)}, {s.start}–{end // 60:02d}:{end % 60:02d}")
    if s.action == "create_note":
        return f"Create a note “{s.title}”" + (f" in “{s.folder}”" if s.folder else "") + " in Notes"
    if s.action == "notify":
        return f"Show a notification: “{s.title}: {s.message}”"
    if s.action == "quit_apps":
        return f"Quit {', '.join(s.apps)}"
    if s.action == "open_folder":
        return f"Open ~/{s.folder} in Finder"
    return s.action


def dry_run(spec: AutomationSpec) -> list[dict]:
    """Run every script with HELM_DRY_RUN=1 and ALL writes denied: shows what it would do."""
    from . import scripts as SC
    out = []
    for i, s in enumerate(spec.steps):
        if s.action != "script":
            continue
        try:
            r = SC.run_code(s.language, s.code, writes=s.perms.writes, network=s.perms.network,
                            timeout_s=min(s.timeout_s, 60), cwd=s.cwd, dry_run=True)
            out.append({"step": i, "purpose": s.purpose, "ok": r.ok, "output": r.tail(1500)})
        except SC.ScriptError as e:
            out.append({"step": i, "purpose": s.purpose, "ok": False, "output": str(e)})
    return out


# ---- install / run / undo -------------------------------------------------------------

class InstallError(RuntimeError):
    pass


def _log_moves(conn, aid: int, run_id: Optional[int], log: list[dict], now: float) -> int:
    n = 0
    for m in log:
        if "src" in m:
            conn.execute("INSERT INTO automation_moves (automation_id, run_id, ts, src, dst) VALUES (?,?,?,?,?)",
                         (aid, run_id, now, m["src"], m["dst"]))
            n += 1
        elif "created_dir" in m:
            conn.execute("INSERT INTO automation_moves (automation_id, run_id, ts, src, dst) VALUES (?,?,?,?,?)",
                         (aid, run_id, now, "", m["created_dir"]))
    return n


def install(conn: sqlite3.Connection, spec: AutomationSpec, prof: dict, *, approve_system_changes: bool,
            recommendation_id: Optional[int] = None, pattern_id: Optional[int] = None,
            source: str = "recommendation", now: Optional[float] = None) -> int:
    """Caller has shown plan() and gotten a yes. Returns the automation id."""
    now = time.time() if now is None else now
    problems = verify(spec, prof)
    if problems:
        raise InstallError("this doesn't fit your Mac: " + "; ".join(problems))
    pl = plan(spec, now)
    if pl.system_changes and not approve_system_changes:
        raise InstallError("needs your OK for system changes: " + "; ".join(pl.system_changes))
    aid = learning.create_automation(
        conn, title=spec.title, pattern_id=pattern_id, template_id=spec.trigger.type,
        params={"spec": spec.model_dump(), "recommendation_id": recommendation_id, "source": source,
                "pins": {str(i): __import__("hashlib").sha256(st.code.encode()).hexdigest()
                         for i, st in enumerate(spec.steps) if st.action == "script"}},
        undo={"aliases": [], "zshrc": False}, baseline_seconds=spec.baseline_seconds_per_run,
        recipe_id=source, now=now)
    undo = {"aliases": [], "zshrc": False}
    try:
        for s in spec.steps:
            if s.action == "shell_alias":
                if pl.system_changes:
                    undo["zshrc"] = bool(A.add_source_line())
                A.add_alias(s)
                undo["aliases"].append(s.name)
            elif s.action == "move_files_rule" and s.existing:
                # one-time tidy-up: logged + undoable, but NOT counted as time saved
                _log_moves(conn, aid, None, A.move_files(s, A.candidates(s, now, stable=False)), now)
            elif s.action == "calendar_block":
                record_item(conn, aid, A.create_calendar_block(s, now), now)
    except Exception as e:
        _revert_config(undo)
        try:
            remove_items(conn, aid)
        except Exception:
            pass
        conn.execute("UPDATE automations SET status='off', status_reason=? WHERE id=?", (f"install failed: {e}", aid))
        raise InstallError(f"install failed and was rolled back: {e}") from e
    conn.execute("UPDATE automations SET undo=? WHERE id=?", (json.dumps(undo), aid))
    if recommendation_id is not None:
        row = conn.execute("SELECT status FROM recommendations WHERE id=?", (recommendation_id,)).fetchone()
        if row and row["status"] not in ("approved", "denied"):
            conn.execute("UPDATE recommendations SET status='approved', decided_at=? WHERE id=?", (now, recommendation_id))
            conn.execute("INSERT INTO feedback (recommendation_id, response, note, created_at) VALUES (?,?,?,?)",
                         (recommendation_id, "approved", f"installed as automation #{aid}", now))
    audit(conn, "install", f"automation={aid}", ts=now)
    from . import code_export
    code_export.mark(aid, spec, "Installed")   # a readable copy of its code, for you
    return aid


def spec_of(row: sqlite3.Row) -> AutomationSpec:
    return AutomationSpec.model_validate(json.loads(row["params"])["spec"])


def _revert_config(undo: dict) -> None:
    for name in undo.get("aliases", []):
        A.remove_alias(name)
    if undo.get("zshrc"):
        A.remove_source_line()


def execute(conn: sqlite3.Connection, aid: int, trigger: str, now: Optional[float] = None,
            only_new_files: bool = False) -> Optional[int]:
    """Run an automation's steps once. Records the run (or a failure). Returns run id."""
    row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
    if row is None or row["status"] != "active":
        return None
    spec = spec_of(row)
    t0 = time.time() if now is None else now
    moved, logs, units = 0, [], 1
    try:
        for s in spec.steps:
            if s.action == "move_files_rule":
                files = A.candidates(s, t0, stable=True)
                log = A.move_files(s, files)
                logs.append(log)
                moved += sum(1 for m in log if "src" in m)
            elif s.action == "open_apps":
                A.open_apps(s)
            elif s.action == "open_urls":
                A.open_urls(s)
            elif s.action == "run_shortcut":
                A.run_shortcut(s)
            elif s.action in A.EVERYDAY:
                run_everyday_step(conn, aid, s, t0)
            elif s.action == "script":
                res = run_script_step(conn, aid, spec.steps.index(s))
                if not res.ok:   # exit code OR anything the sandbox blocked
                    raise A.ActionError(f"script didn't work (exit {res.exit_code}, blocked: {res.denials}): {res.tail(200)}")
                if s.verify is not None and not run_check(s.verify, aid)[0]:
                    raise A.ActionError("script ran but its check says it didn't take effect")
            elif s.action == "run_in_terminal":
                pass  # interactive: only during setup (setup_flow), never unattended
        outcome = "ok"
    except Exception as e:
        outcome = "failed"
        audit(conn, "run_failed", f"automation={aid}: {str(e)[:150]}")
    t1 = time.time() if now is None else now + 0.5
    is_file_rule = any(s.action == "move_files_rule" for s in spec.steps)
    if outcome == "ok" and is_file_rule and moved == 0 and trigger != "manual":
        return None  # nothing to do: not a run
    if is_file_rule:
        units = max(moved, 1)
    attended = trigger == "manual"
    run_id = learning.record_run(conn, aid, t0, t1, trigger=trigger, outcome=outcome, attended=attended)
    if units > 1:  # each file moved replaces one manual move
        conn.execute("UPDATE automation_runs SET baseline_seconds=baseline_seconds*?, "
                     "saved_seconds=baseline_seconds*? - user_seconds WHERE id=? AND outcome='ok'",
                     (units, units, run_id))
    for log in logs:
        _log_moves(conn, aid, run_id, log, t0)
    return run_id


def record_item(conn: sqlite3.Connection, aid: int, item: Optional[dict], now: Optional[float] = None) -> None:
    if not item or not item.get("ref"):
        return
    conn.execute("INSERT INTO automation_items (automation_id, kind, ref, extra, label, created_at) VALUES (?,?,?,?,?,?)",
                 (aid, item["kind"], item["ref"], json.dumps(item.get("extra") or {}), item.get("label", ""),
                  time.time() if now is None else now))


def run_everyday_step(conn: sqlite3.Connection, aid: int, step, now: Optional[float] = None) -> None:
    """Reminders / notes / notifications / quitting apps / opening folders. Records what it created."""
    record_item(conn, aid, A.run_everyday(step, now), now)


def remove_items(conn: sqlite3.Connection, aid: int, kinds: Optional[tuple] = None) -> tuple[int, list[str]]:
    """Delete what everyday actions created in your apps (newest first). → (removed, problems)."""
    rows = conn.execute("SELECT * FROM automation_items WHERE automation_id=? AND removed_at IS NULL ORDER BY id DESC",
                        (aid,)).fetchall()
    removed, problems = 0, []
    for r in rows:
        if kinds and r["kind"] not in kinds:
            continue
        try:
            A.remove_item(r["kind"], r["ref"], json.loads(r["extra"] or "{}"))
            removed += 1
            conn.execute("UPDATE automation_items SET removed_at=? WHERE id=?", (time.time(), r["id"]))
        except Exception as e:
            problems.append(f"couldn't remove {r['kind'].replace('_', ' ')} “{r['label']}”: {e}")
    return removed, problems


def scripts_dir(aid: int) -> Path:
    from .config import load_config
    return load_config().data_dir / "automation_runs" / str(aid)


def run_script_step(conn: sqlite3.Connection, aid: int, idx: int, run_id: Optional[int] = None, on_output=None):
    """Snapshot → run (sandboxed, pinned) → record changes. Returns scripts.RunResult."""
    from . import scripts as SC
    row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
    spec = spec_of(row)
    st = spec.steps[idx]
    pin = (json.loads(row["params"]).get("pins") or {}).get(str(idx))
    started = time.time()
    sr = conn.execute("INSERT INTO script_runs (automation_id, step_index, run_id, started_at) VALUES (?,?,?,?)",
                      (aid, idx, run_id, started)).lastrowid
    snap_dir = scripts_dir(aid) / f"snap-{sr}"
    manifest = SC.snapshot(st.perms.writes, snap_dir)
    try:
        res = SC.run_code(st.language, st.code, writes=st.perms.writes, network=st.perms.network,
                          timeout_s=st.timeout_s, cwd=st.cwd, expected_sha=pin, workdir=scripts_dir(aid),
                          on_output=on_output)
    except SC.ScriptError as e:
        res = SC.RunResult(126, "", str(e), 0.0)
    changes = SC.changes_since(manifest)
    conn.execute("UPDATE script_runs SET ended_at=?, exit_code=?, output=?, snapshot_dir=?, changes=? WHERE id=?",
                 (time.time(), res.exit_code, res.tail(4000), str(snap_dir), json.dumps(changes), sr))
    return res


def run_check(check, aid: int) -> tuple[bool, str]:
    """A verify check: read-only sandbox (writes only to its own temp)."""
    from . import scripts as SC
    try:
        r = SC.run_code(check.language, check.code, writes=[], network=check.network, timeout_s=60,
                        workdir=scripts_dir(aid))
        return r.exit_code == 0 and not r.timed_out, r.tail(800)
    except SC.ScriptError as e:
        return False, str(e)


def rollback_last_attempt(conn: sqlite3.Connection, aid: int, idx: int) -> dict:
    """Put back the files a failed attempt of this step changed (so a retry starts clean)."""
    from . import scripts as SC
    r = conn.execute("SELECT * FROM script_runs WHERE automation_id=? AND step_index=? AND undone_at IS NULL "
                     "ORDER BY id DESC LIMIT 1", (aid, idx)).fetchone()
    if r is None or not r["snapshot_dir"] or not r["changes"]:
        return {"restored": 0, "removed": 0, "failed": []}
    mf = Path(r["snapshot_dir"]) / "manifest.json"
    done = SC.restore(json.loads(mf.read_text()), json.loads(r["changes"])) if mf.exists() else {"restored": 0, "removed": 0, "failed": []}
    conn.execute("UPDATE script_runs SET undone_at=? WHERE id=?", (time.time(), r["id"]))
    return done


def replace_step(conn: sqlite3.Connection, aid: int, idx: int, new_step: dict) -> "AutomationSpec":
    """Swap in a fixed step (after your OK); re-validates the whole spec and re-pins its hash."""
    import hashlib
    row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
    params = json.loads(row["params"])
    spec = params["spec"]
    spec["steps"][idx] = new_step
    validated = AutomationSpec.model_validate(spec)
    params["spec"] = validated.model_dump()
    params["pins"] = {str(i): hashlib.sha256(st.code.encode()).hexdigest()
                      for i, st in enumerate(validated.steps) if st.action == "script"}
    conn.execute("UPDATE automations SET params=? WHERE id=?", (json.dumps(params), aid))
    audit(conn, "step_fixed", f"automation={aid} step={idx}")
    from . import code_export
    code_export.mark(aid, validated, f"Step {idx + 1} was fixed")
    return validated


def undo_everything(conn: sqlite3.Connection, aid: int, reason: str = "undone by you") -> dict:
    """One click: reverse everything this automation did, newest first.
    file snapshots → the scripts' own undo → file moves → config (aliases/zshrc) → off."""
    from . import scripts as SC
    row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
    if row is None:
        raise KeyError(aid)
    spec = spec_of(row)
    report = {"files_restored": 0, "files_removed": 0, "undo_scripts": 0, "moves_back": 0, "items_removed": 0,
              "problems": []}
    n, probs = remove_items(conn, aid)
    report["items_removed"], report["problems"] = n, report["problems"] + probs
    runs = conn.execute("SELECT * FROM script_runs WHERE automation_id=? AND undone_at IS NULL ORDER BY id DESC",
                        (aid,)).fetchall()
    for r in runs:
        if r["snapshot_dir"] and r["changes"]:
            mf = Path(r["snapshot_dir"]) / "manifest.json"
            if mf.exists():
                done = SC.restore(json.loads(mf.read_text()), json.loads(r["changes"]))
                report["files_restored"] += done["restored"]
                report["files_removed"] += done["removed"]
                report["problems"] += done["failed"]
    for idx in sorted({r["step_index"] for r in runs}, reverse=True):
        st = spec.steps[idx]
        try:
            res = SC.run_code(st.language, st.undo_code, writes=st.perms.writes, network=st.perms.network,
                              timeout_s=st.timeout_s, cwd=st.cwd, workdir=scripts_dir(aid))
            report["undo_scripts"] += 1
            if not res.ok:
                report["problems"].append(f"undo for “{st.purpose[:50]}” exited {res.exit_code}: {res.tail(300)}")
        except SC.ScriptError as e:
            report["problems"].append(str(e))
    conn.execute("UPDATE script_runs SET undone_at=? WHERE automation_id=? AND undone_at IS NULL", (time.time(), aid))
    back, _ = undo_moves(conn, aid)
    report["moves_back"] = back
    HelmExecutor(conn).uninstall(row)
    conn.execute("UPDATE automations SET status='off', status_reason=?, undone_at=? WHERE id=?", (reason, time.time(), aid))
    audit(conn, "undo_everything", f"automation={aid}")
    from . import code_export
    code_export.mark(aid, spec, "Undone: everything it did was reversed. Kept here for reference")
    return report


def turn_off(conn: sqlite3.Connection, aid: int, reason: str = "turned off by you") -> None:
    row = conn.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
    if row is None:
        raise KeyError(aid)
    HelmExecutor(conn).uninstall(row)
    conn.execute("UPDATE automations SET status='off', status_reason=?, undone_at=? WHERE id=?",
                 (reason, time.time(), aid))
    audit(conn, "turn_off", f"automation={aid}")


def undo_moves(conn: sqlite3.Connection, aid: int) -> tuple[int, int]:
    rows = conn.execute("SELECT * FROM automation_moves WHERE automation_id=? AND undone_at IS NULL ORDER BY id",
                        (aid,)).fetchall()
    log = [({"created_dir": r["dst"]} if not r["src"] else {"src": r["src"], "dst": r["dst"]}) for r in rows]
    back, skipped = A.undo_moves(log)
    conn.execute("UPDATE automation_moves SET undone_at=? WHERE automation_id=? AND undone_at IS NULL",
                 (time.time(), aid))
    audit(conn, "undo_moves", f"automation={aid} back={back} skipped={skipped}")
    return back, skipped


class HelmExecutor:
    """What the learning loop calls to revert / re-enable an automation."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def uninstall(self, row) -> None:
        undo = json.loads(row["undo"] or "{}")
        _revert_config(undo)
        remove_items(self.conn, row["id"], kinds=("calendar_event",))   # an ongoing block stops with the automation

    def install(self, row) -> None:
        spec = spec_of(row)
        live = self.conn.execute("SELECT COUNT(*) FROM automation_items WHERE automation_id=? AND kind='calendar_event'"
                                 " AND removed_at IS NULL", (row["id"],)).fetchone()[0]
        for s in spec.steps:
            if s.action == "calendar_block" and not live:
                record_item(self.conn, row["id"], A.create_calendar_block(s))
            if s.action == "shell_alias":
                try:
                    A.add_alias(s)
                except A.ActionError:
                    pass  # already there


# ---- the runner (only while HELM is open) ---------------------------------------------

class Runner:
    """Ticks every few seconds inside the HELM app: file rules + daily triggers."""

    def __init__(self, db_path: Path, every_s: float = 5.0, on_run=None):
        import threading
        self.db_path, self.every_s = db_path, every_s
        self.on_run = on_run  # (automation_id, run_id) → e.g. a notification
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="helm-runner", daemon=True)
        self.errors = 0

    def start(self) -> "Runner":
        self._t.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def tick(self, now: Optional[float] = None) -> int:
        from .db import connect
        now = time.time() if now is None else now
        ran = 0
        with connect(self.db_path) as conn:
            for row in conn.execute("SELECT * FROM automations WHERE status='active'").fetchall():
                try:
                    spec = spec_of(row)
                except Exception:
                    continue
                t = spec.trigger
                rid = None
                if t.type == "file_appears":
                    rid = execute(conn, row["id"], "file", now)
                elif t.type == "daily":
                    hh, mm = map(int, t.at.split(":"))
                    lt = time.localtime(now)
                    due_today = (lt.tm_hour, lt.tm_min) >= (hh, mm)
                    last = conn.execute("SELECT MAX(started_at) FROM automation_runs WHERE automation_id=?",
                                        (row["id"],)).fetchone()[0]
                    ran_today = last is not None and time.localtime(last)[:3] == lt[:3]
                    if due_today and not ran_today:
                        rid = execute(conn, row["id"], "schedule", now)
                if rid is not None:
                    ran += 1
                    if self.on_run:
                        try:
                            self.on_run(row["id"], rid)
                        except Exception:
                            pass
        return ran

    def _loop(self) -> None:
        import logging
        while not self._stop.wait(self.every_s):
            try:
                self.tick()
            except Exception:
                self.errors += 1
                if self.errors in (1, 10, 100):
                    logging.getLogger("helm").exception("automation runner tick failed")


def describe_run(conn: sqlite3.Connection, run_id: int) -> tuple[str, str]:
    """(title, one-line summary) for a run notification."""
    r = conn.execute("""SELECT r.*, a.title FROM automation_runs r JOIN automations a ON a.id=r.automation_id
                        WHERE r.id=?""", (run_id,)).fetchone()
    moved = [Path(m["dst"]).name for m in conn.execute(
        "SELECT dst FROM automation_moves WHERE run_id=? AND src != ''", (run_id,))]
    if r["outcome"] != "ok":
        return r["title"], "Didn't work this time. HELM is keeping an eye on it."
    what = f"Moved {', '.join(moved[:2])}{f' +{len(moved) - 2} more' if len(moved) > 2 else ''}" if moved else "Done"
    return r["title"], f"{what} · saved {learning.fmt_duration(r['saved_seconds'])}"
