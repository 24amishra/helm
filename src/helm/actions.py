"""The vetted action library: the ONLY things an automation can do.

Automations are specs (data) naming these actions with validated params; Helm
executes them. (Model-written code exists only as the sandboxed `script` action.)
Everyday actions (Reminders, Calendar, Notes, notifications, quitting apps, opening
folders) cover common non-developer routines without any code. Every action has a dry run (`plan`) and every
persistent change is recorded so it can be undone.

Safety rules (tested in tests/test_actions.py):
  * file actions stay inside your home folder, never touch ~/Library, dotfiles,
    app bundles, or anything through a symlink that leaves home
  * moves never overwrite (name collisions get " (2)"), never delete, are logged
    with src/dst so each one can be moved back
  * URLs must be https; apps are opened by name via LaunchServices
  * shell aliases live in ~/.helm_aliases.zsh; adding the one `source` line to
    ~/.zshrc is a separate, explicitly-approved change, undone by removing it
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

TEMP_EXTS = {".crdownload", ".download", ".part", ".partial", ".tmp"}
STABLE_S = 3.0  # a file must be unchanged this long before a rule touches it (still downloading?)
_SCREENSHOT = re.compile(r"^(screenshot|screen shot|cleanshot)[ _-]", re.I)
_DUP = re.compile(r"( \(\d+\)| copy( \d+)?)$", re.I)
FORBIDDEN_TOP = {"Library", "Applications", ".Trash", ".ssh", ".gnupg", ".config"}


class ActionError(ValueError):
    pass


def home() -> Path:
    return Path(os.environ.get("HELM_FILES_HOME", Path.home())).resolve()


def safe_dir(rel: str, must_exist: bool = False) -> Path:
    """Resolve a folder given relative to home ('Documents/School'); refuse anything risky."""
    if not rel or rel.startswith(("/", "~")) or "\x00" in rel:
        raise ActionError(f"folder must be relative to your home folder: {rel!r}")
    parts = Path(rel).parts
    if any(p in ("..", ".") or p.startswith(".") for p in parts) or parts[0] in FORBIDDEN_TOP:
        raise ActionError(f"not an allowed folder: {rel!r}")
    p = (home() / rel).resolve()
    if home() not in p.parents:
        raise ActionError(f"folder escapes your home folder: {rel!r}")
    if any(part.endswith(".app") for part in p.parts):
        raise ActionError("won't touch app bundles")
    if must_exist and not p.is_dir():
        raise ActionError(f"folder doesn't exist: {rel}")
    return p


# ---- params ---------------------------------------------------------------------

class _P(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FileMatch(_P):
    extensions: list[str] = Field(default_factory=list, max_length=20,
                                  description='file extensions to match, e.g. [".pdf"]; empty = any file')
    name_contains: list[str] = Field(default_factory=list, max_length=10,
                                     description="match only names containing any of these (case-insensitive)")
    older_than_days: Optional[int] = Field(default=None, ge=1, le=3650,
                                           description="match only files not modified for this many days")
    screenshots_only: bool = Field(default=False, description="match only macOS screenshots")
    duplicates_only: bool = Field(default=False, description='match only names like "x (1).pdf" / "x copy.pdf"')

    @field_validator("extensions")
    @classmethod
    def _dots(cls, v):
        return [e.lower() if e.startswith(".") else "." + e.lower() for e in v]

    def matches(self, p: Path, now: float) -> bool:
        if p.suffix.lower() in TEMP_EXTS or p.name.startswith("."):
            return False
        if self.extensions and p.suffix.lower() not in self.extensions:
            return False
        if self.name_contains and not any(s.lower() in p.name.lower() for s in self.name_contains):
            return False
        if self.screenshots_only and not _SCREENSHOT.match(p.name):
            return False
        if self.duplicates_only and not _DUP.search(p.stem):
            return False
        if self.older_than_days is not None:
            try:
                if now - p.stat().st_mtime < self.older_than_days * 86400:
                    return False
            except OSError:
                return False
        return True


class MoveFilesRule(_P):
    action: Literal["move_files_rule"] = "move_files_rule"
    source: str = Field(description='folder to watch, relative to home, e.g. "Downloads" (top level only)')
    dest: str = Field(description='destination folder relative to home, e.g. "Documents/School" (created if missing)')
    match: FileMatch = Field(default_factory=FileMatch)
    existing: bool = Field(default=True, description="true = also move matching files already in source at setup "
                           "and on Run now; false = only files that appear later. Name collisions are always "
                           "handled by renaming to \"name (2)\"; nothing is ever overwritten or deleted.")


class OpenApps(_P):
    action: Literal["open_apps"] = "open_apps"
    apps: list[str] = Field(min_length=1, max_length=10, description="app names exactly as in installed_apps")

    @field_validator("apps")
    @classmethod
    def _names(cls, v):
        for a in v:
            if not re.fullmatch(r"[\w .&+()'-]{1,60}", a):
                raise ValueError(f"bad app name: {a!r}")
        return v


class OpenUrls(_P):
    action: Literal["open_urls"] = "open_urls"
    urls: list[str] = Field(min_length=1, max_length=12, description="https URLs only")
    browser: Optional[str] = Field(default="Google Chrome", description="an installed browser app name, or null for the default")

    @field_validator("urls")
    @classmethod
    def _https(cls, v):
        for u in v:
            if not re.fullmatch(r"https://[^\s\"'<>]{3,500}", u):
                raise ValueError(f"only https URLs: {u!r}")
        return v


class RunShortcut(_P):
    action: Literal["run_shortcut"] = "run_shortcut"
    name: str = Field(min_length=1, max_length=80, description="an existing Shortcut's exact name")


class ShellAlias(_P):
    action: Literal["shell_alias"] = "shell_alias"
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,30}$", description="alias name, lowercase")
    command: str = Field(min_length=1, max_length=300, description="zsh command; no single quotes or newlines")

    @field_validator("command")
    @classmethod
    def _no_tricks(cls, v):
        if "\n" in v or "'" in v:
            raise ValueError("alias command can't contain newlines or single quotes")
        return v


class Check(_P):
    language: Literal["zsh", "bash", "python3"] = "zsh"
    code: str = Field(min_length=1, max_length=2000, description="read-only check; exit 0 = it worked")
    network: bool = False


class Manual(_P):
    action: Literal["manual"] = "manual"
    instruction: str = Field(min_length=3, max_length=1000, description="ONE precise step the person does "
                             "themselves; split longer guidance into several manual steps")
    verify: Optional[Check] = Field(default=None, description="read-only check HELM runs when they say it's done, "
                                    "proving it really happened (e.g. `test -d ~/Documents/Taxes`, "
                                    "`claude mcp list | grep -q notion`, `defaults read ...`). Include one whenever "
                                    "any program can observe the result; null only if nothing can")


class ScriptPerms(_P):
    writes: list[str] = Field(default_factory=list, max_length=10,
                              description="folders the script may write to (relative to home, or /opt/homebrew, "
                              "/usr/local, /Applications); everything else is read-only, enforced by macOS")
    network: bool = Field(default=False, description="true only if it must reach the internet (installs, APIs)")
    network_why: str = Field(default="", max_length=200, description="what it connects to and why")
    programs: list[str] = Field(default_factory=list, max_length=12, description="programs it runs, e.g. brew, claude, gh")


class Script(_P):
    action: Literal["script"] = "script"
    purpose: str = Field(min_length=3, max_length=300, description="plain-English: what this does, for the person")
    language: Literal["zsh", "bash", "python3", "osascript"] = "zsh"
    code: str = Field(min_length=1, max_length=20000, description="the script; idempotent; when HELM_DRY_RUN=1 it "
                      "must only PRINT what it would do and change nothing")
    undo_code: str = Field(min_length=1, max_length=10000, description="script that reverses it (same language)")
    perms: ScriptPerms = Field(default_factory=ScriptPerms)
    timeout_s: int = Field(default=300, ge=5, le=1800)
    cwd: Optional[str] = Field(default=None, description="working folder relative to home (optional)")
    verify: Optional["Check"] = Field(default=None, description="read-only check that it REALLY worked "
                                      "(exit 0 = success), e.g. `claude mcp list | grep -q notion`")


class RunInTerminal(_P):
    action: Literal["run_in_terminal"] = "run_in_terminal"
    purpose: str = Field(min_length=3, max_length=300, description="what the person will see and do")
    command: str = Field(min_length=1, max_length=2000, description="interactive command(s) opened in Terminal "
                         "for the person (logins, prompts)")
    verify: Optional[Check] = Field(default=None, description="how HELM confirms it worked afterwards")


# ---- everyday actions (Reminders, Calendar, Notes, notifications, focus) ----------------
# Driven through AppleScript with every value passed as an argument (never pasted into
# the script text), so nothing a person or model writes can change what the script does.
# Anything these create is recorded (automation_items) and removed by one-click undo.

DayCode = Literal["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"
NEVER_QUIT = {"finder", "dock", "systemuiserver", "loginwindow", "helm", "controlcenter", "windowserver"}


class Reminder(_P):
    action: Literal["reminder"] = "reminder"
    title: str = Field(min_length=1, max_length=200, description="the reminder; {date} is replaced with today's date")
    list_name: str = Field(default="", max_length=60, description="an existing Reminders list; empty = their default "
                           "list (falls back to the default if the list doesn't exist)")
    notes: str = Field(default="", max_length=1000)
    due_at: Optional[str] = Field(default=None, pattern=_HHMM, description="HH:MM due (and alert) time: today, or "
                                  "tomorrow if that time has passed; null = no due time")


class CalendarBlock(_P):
    action: Literal["calendar_block"] = "calendar_block"
    title: str = Field(min_length=1, max_length=200, description="event name, e.g. \"Focus time\"")
    calendar: str = Field(default="", max_length=80, description="an existing calendar's name; empty = their first "
                          "writable calendar")
    start: str = Field(pattern=_HHMM, description="start time HH:MM")
    minutes: int = Field(ge=5, le=600, description="length in minutes")
    days: list[DayCode] = Field(min_length=1, max_length=7, description="weekdays it repeats on, e.g. "
                                "[\"MO\",\"TU\",\"WE\",\"TH\",\"FR\"]. Created ONCE at install as a repeating "
                                "event; removed when turned off or undone")
    notes: str = Field(default="", max_length=1000)

    @field_validator("days")
    @classmethod
    def _uniq(cls, v):
        return list(dict.fromkeys(v))


class CreateNote(_P):
    action: Literal["create_note"] = "create_note"
    title: str = Field(min_length=1, max_length=200, description="note title; {date} = today's date")
    body: str = Field(default="", max_length=5000, description="plain text, one line per line; {date} = today's date. "
                      "Good for templates: daily log, meeting notes, checklist")
    folder: str = Field(default="", max_length=60, description="an existing Notes folder; empty = default")


class Notify(_P):
    action: Literal["notify"] = "notify"
    title: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=200, description="a short nudge shown as a macOS notification")


class QuitApps(_P):
    action: Literal["quit_apps"] = "quit_apps"
    apps: list[str] = Field(min_length=1, max_length=10, description="apps to quit politely (for focus); apps "
                            "that aren't running are left alone; unsaved work prompts as usual")

    @field_validator("apps")
    @classmethod
    def _names(cls, v):
        for a in v:
            if not re.fullmatch(r"[\w .&+()'-]{1,60}", a):
                raise ValueError(f"bad app name: {a!r}")
            if a.lower().removesuffix(".app") in NEVER_QUIT:
                raise ValueError(f"HELM won't quit {a}")
        return v


class OpenFolder(_P):
    action: Literal["open_folder"] = "open_folder"
    folder: str = Field(description='folder relative to home, opened in Finder, e.g. "Documents/School"')


Step = Union[MoveFilesRule, OpenApps, OpenUrls, RunShortcut, ShellAlias, Manual, Script, RunInTerminal,
             Reminder, CalendarBlock, CreateNote, Notify, QuitApps, OpenFolder]
EVERYDAY = ("reminder", "calendar_block", "create_note", "notify", "quit_apps", "open_folder")


# ---- file moves -------------------------------------------------------------------

def _free_target(dest_dir: Path, name: str) -> Path:
    t = dest_dir / name
    if not t.exists():
        return t
    stem, suf = os.path.splitext(name)
    for i in range(2, 1000):
        c = dest_dir / f"{stem} ({i}){suf}"
        if not c.exists():
            return c
    raise ActionError("too many name collisions")


def candidates(rule: MoveFilesRule, now: Optional[float] = None, stable: bool = True) -> list[Path]:
    """Files the rule would move right now (top level of the source folder only)."""
    now = time.time() if now is None else now
    src = safe_dir(rule.source, must_exist=True)
    dest = safe_dir(rule.dest)
    out = []
    for e in sorted(os.scandir(src), key=lambda e: e.name):
        if not e.is_file(follow_symlinks=False):
            continue
        p = Path(e.path)
        if dest == src or not rule.match.matches(p, now):
            continue
        if stable:
            try:
                if now - p.stat().st_mtime < STABLE_S:
                    continue  # still being written
            except OSError:
                continue
        out.append(p)
    return out


def move_files(rule: MoveFilesRule, files: list[Path]) -> list[dict]:
    """Move files; returns a log of {src, dst} for undo. Never overwrites, never deletes."""
    dest = safe_dir(rule.dest)
    created = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    log = []
    for f in files:
        if not f.exists():
            continue
        target = _free_target(dest, f.name)
        shutil.move(str(f), str(target))
        log.append({"src": str(f), "dst": str(target)})
    if created and log:
        log.insert(0, {"created_dir": str(dest)})
    return log


def undo_moves(log: list[dict]) -> tuple[int, int]:
    """Move files back. Skips (and counts) any whose original spot is taken or that are gone."""
    back = skipped = 0
    for m in reversed(log):
        if "created_dir" in m:
            d = Path(m["created_dir"])
            try:
                d.rmdir()  # only if empty
            except OSError:
                pass
            continue
        src, dst = Path(m["src"]), Path(m["dst"])
        if dst.exists() and not src.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            back += 1
        else:
            skipped += 1
    return back, skipped


# ---- runtime actions ---------------------------------------------------------------

def _run(cmd: list[str], timeout: float = 15) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise ActionError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[:200]}")


def open_apps(step: OpenApps) -> None:
    for a in step.apps:
        _run(["open", "-a", a])


def open_urls(step: OpenUrls) -> None:
    cmd = ["open"] + (["-a", step.browser] if step.browser else []) + step.urls
    _run(cmd)


def shortcut_exists(name: str) -> bool:
    try:
        r = subprocess.run(["shortcuts", "list"], capture_output=True, text=True, timeout=15)
        return name in r.stdout.splitlines()
    except Exception:
        return False


def run_shortcut(step: RunShortcut) -> None:
    _run(["shortcuts", "run", step.name], timeout=120)


# ---- everyday actions: AppleScript ------------------------------------------------------

def _osa(script: str, args: list[str], timeout: float = 30) -> str:
    """Run AppleScript with values passed as argv (never interpolated). Returns stdout."""
    r = subprocess.run(["osascript", "-", *args], input=script, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        if "-1743" in err or "Not authorized" in err:
            raise ActionError("macOS hasn't let HELM control that app yet: allow it in System Settings → "
                              "Privacy & Security → Automation, then try again")
        raise ActionError(f"AppleScript failed: {err[:200]}")
    return r.stdout.strip()


def fill_date(text: str, now: Optional[float] = None) -> str:
    return text.replace("{date}", time.strftime("%A, %B %-d", time.localtime(time.time() if now is None else now)))


def _day_and_secs(hhmm: str, days: Optional[list[str]] = None, now: Optional[float] = None) -> tuple[int, int]:
    """Next occurrence of HH:MM (on one of `days`, if given) → (days from today, seconds into that day)."""
    lt = time.localtime(time.time() if now is None else now)
    h, m = map(int, hhmm.split(":"))
    secs = h * 3600 + m * 60
    order = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
    for ahead in range(0, 8):
        wd = order[(lt.tm_wday + ahead) % 7]
        if ahead == 0 and secs <= lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec:
            continue
        if not days or wd in days:
            return ahead, secs
    return 7, secs


_REMINDER = """on run argv
  set {t, lst, nt, dueDays, dueSecs} to argv
  tell application "Reminders"
    set L to default list
    if lst is not "" then
      if exists list lst then set L to list lst
    end if
    set r to make new reminder at end of reminders of L with properties {name:t}
    if nt is not "" then set body of r to nt
    if dueDays is not "" then
      set d to (current date)
      set time of d to (dueSecs as integer)
      set d to d + (dueDays as integer) * days
      set due date of r to d
      set remind me date of r to d
    end if
    return id of r
  end tell
end run"""

_DELETE_REMINDER = """on run argv
  tell application "Reminders"
    set rs to (every reminder whose id is (item 1 of argv))
    repeat with r in rs
      delete r
    end repeat
    return (count of rs)
  end tell
end run"""

_EVENT = """on run argv
  set {t, calName, startDays, startSecs, durMin, rrule, nt} to argv
  tell application "Calendar"
    if calName is not "" and (exists calendar calName) then
      set C to calendar calName
    else
      set C to first calendar whose writable is true
    end if
    set s to (current date)
    set time of s to (startSecs as integer)
    set s to s + (startDays as integer) * days
    set e to s + (durMin as integer) * minutes
    set ev to make new event at end of events of C with properties {summary:t, start date:s, end date:e}
    set recurrence of ev to rrule
    if nt is not "" then set description of ev to nt
    return (uid of ev) & linefeed & (name of C)
  end tell
end run"""

_DELETE_EVENT = """on run argv
  tell application "Calendar"
    set n to 0
    repeat with C in calendars
      if (item 2 of argv) is "" or name of C is (item 2 of argv) then
        set evs to (every event of C whose uid is (item 1 of argv))
        repeat with ev in evs
          delete ev
          set n to n + 1
        end repeat
      end if
    end repeat
    return n
  end tell
end run"""

_NOTE = """on run argv
  set {html, fld} to argv
  tell application "Notes"
    if fld is not "" and (exists folder fld) then
      set n to make new note at folder fld with properties {body:html}
    else
      set n to make new note with properties {body:html}
    end if
    return id of n
  end tell
end run"""

_DELETE_NOTE = """on run argv
  tell application "Notes"
    if exists note id (item 1 of argv) then
      delete note id (item 1 of argv)
      return 1
    end if
    return 0
  end tell
end run"""

_NOTIFY = """on run argv
  display notification (item 2 of argv) with title "HELM" subtitle (item 1 of argv)
end run"""

_QUIT = """on run argv
  set quitted to {}
  repeat with a in argv
    set a to a as text
    if application a is running then
      try
        with timeout of 15 seconds
          tell application a to quit
        end timeout
        set end of quitted to a
      end try
    end if
  end repeat
  set AppleScript's text item delimiters to ", "
  return quitted as text
end run"""


def create_reminder(step: Reminder, now: Optional[float] = None) -> dict:
    d, secs = _day_and_secs(step.due_at, None, now) if step.due_at else ("", "")
    title = fill_date(step.title, now)
    rid = _osa(_REMINDER, [title, step.list_name, fill_date(step.notes, now), str(d), str(secs)])
    return {"kind": "reminder", "ref": rid, "label": title}


def create_calendar_block(step: CalendarBlock, now: Optional[float] = None) -> dict:
    d, secs = _day_and_secs(step.start, step.days, now)
    rrule = f"FREQ=WEEKLY;INTERVAL=1;BYDAY={','.join(step.days)}"
    out = _osa(_EVENT, [step.title, step.calendar, str(d), str(secs), str(step.minutes), rrule, step.notes])
    uid, _, cal = out.partition("\n")
    return {"kind": "calendar_event", "ref": uid.strip(), "extra": {"calendar": cal.strip()}, "label": step.title}


def _note_html(title: str, body: str) -> str:
    import html as _h
    lines = [f"<div><h1>{_h.escape(title)}</h1></div>"]
    lines += [f"<div>{_h.escape(l) if l.strip() else '<br>'}</div>" for l in body.splitlines()]
    return "".join(lines)


def create_note(step: CreateNote, now: Optional[float] = None) -> dict:
    title = fill_date(step.title, now)
    nid = _osa(_NOTE, [_note_html(title, fill_date(step.body, now)), step.folder])
    return {"kind": "note", "ref": nid, "label": title}


def notify(step: Notify) -> None:
    _osa(_NOTIFY, [step.title, step.message], timeout=10)


def quit_apps(step: QuitApps) -> str:
    return _osa(_QUIT, list(step.apps), timeout=20 + 15 * len(step.apps))


def open_folder(step: OpenFolder) -> None:
    _run(["open", str(safe_dir(step.folder, must_exist=True))])


def remove_item(kind: str, ref: str, extra: Optional[dict] = None) -> int:
    """Delete something an everyday action created (undo). Returns how many were removed."""
    if not ref:
        return 0
    script = {"reminder": _DELETE_REMINDER, "calendar_event": _DELETE_EVENT, "note": _DELETE_NOTE}[kind]
    args = [ref] + ([(extra or {}).get("calendar", "")] if kind == "calendar_event" else [])
    out = _osa(script, args)
    try:
        return int(out or 0)
    except ValueError:
        return 0


def run_everyday(step, now: Optional[float] = None) -> Optional[dict]:
    """Run one everyday action. Returns a created item to record (for undo), if any."""
    if step.action == "reminder":
        return create_reminder(step, now)
    if step.action == "create_note":
        return create_note(step, now)
    if step.action == "notify":
        notify(step)
    elif step.action == "quit_apps":
        quit_apps(step)
    elif step.action == "open_folder":
        open_folder(step)
    return None   # calendar_block is created once at install, not per run


# ---- shell aliases -----------------------------------------------------------------

ALIAS_FILE = ".helm_aliases.zsh"
SOURCE_LINE = '[ -f "$HOME/.helm_aliases.zsh" ] && source "$HOME/.helm_aliases.zsh"  # added by HELM'


def alias_file() -> Path:
    return home() / ALIAS_FILE


def zshrc() -> Path:
    return home() / ".zshrc"


def zshrc_has_source() -> bool:
    return zshrc().exists() and SOURCE_LINE in zshrc().read_text(encoding="utf-8")


def add_alias(step: ShellAlias) -> dict:
    f = alias_file()
    lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else ["# Managed by HELM. Remove lines here or use `helm automations off`."]
    if any(l.startswith(f"alias {step.name}=") for l in lines):
        raise ActionError(f"alias {step.name!r} already exists in {ALIAS_FILE}")
    lines.append(f"alias {step.name}='{step.command}'")
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"alias": step.name}


def remove_alias(name: str) -> None:
    f = alias_file()
    if not f.exists():
        return
    lines = [l for l in f.read_text(encoding="utf-8").splitlines() if not l.startswith(f"alias {name}=")]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")


def add_source_line() -> dict:
    """The one ~/.zshrc edit. Callers must have shown it and gotten a yes."""
    z = zshrc()
    text = z.read_text(encoding="utf-8") if z.exists() else ""
    if SOURCE_LINE in text:
        return {}
    z.write_text(text + ("" if text.endswith("\n") or not text else "\n") + SOURCE_LINE + "\n", encoding="utf-8")
    return {"zshrc_source_added": True}


def remove_source_line() -> None:
    z = zshrc()
    if z.exists():
        z.write_text("".join(l for l in z.read_text(encoding="utf-8").splitlines(True) if SOURCE_LINE not in l),
                     encoding="utf-8")


def library_reference() -> str:
    """Exact param reference for the builder prompt, generated from the models above
    (so the prompt and validation can never drift apart)."""
    import json as _json
    lines = []
    for model in (MoveFilesRule, OpenApps, OpenUrls, RunShortcut, ShellAlias, Manual, Script, RunInTerminal,
                  Reminder, CalendarBlock, CreateNote, Notify, QuitApps, OpenFolder):
        schema = model.model_json_schema()
        defs = schema.get("$defs", {})
        props = {k: v for k, v in schema["properties"].items() if k != "action"}

        def show(name, v, indent="    "):
            if "$ref" in v or "allOf" in v:
                ref = (v.get("$ref") or v["allOf"][0]["$ref"]).split("/")[-1]
                sub = defs[ref]["properties"]
                lines.append(f"{indent}{name}: object")
                for k2, v2 in sub.items():
                    show(k2, v2, indent + "  ")
                return
            t = (("one of " + "|".join(map(str, v["enum"]))) if "enum" in v else
                 v.get("type") or "/".join(x.get("type", "?") for x in v.get("anyOf", []) if "type" in x)
                 or ("object" if v.get("anyOf") else "?"))
            if "anyOf" in v and any("$ref" in x for x in v["anyOf"]):
                ref = next(x["$ref"] for x in v["anyOf"] if "$ref" in x).split("/")[-1]
                lines.append(f"{indent}{name}: object or null")
                for k2, v2 in defs[ref]["properties"].items():
                    show(k2, v2, indent + "  ")
                return
            if t == "array":
                it = v.get("items", {})
                if "$ref" in it:
                    it = defs[it["$ref"].split("/")[-1]]
                t = f"array of {('one of ' + '|'.join(it['enum'])) if 'enum' in it else it.get('type', '?')}"
            req = name in schema.get("required", [])
            d = f" (default {_json.dumps(v['default'])})" if "default" in v else ""
            limits = []
            for key, label in (("maxLength", "max {} chars"), ("minLength", "min {} chars"),
                               ("maxItems", "max {} items"), ("minItems", "min {} items"),
                               ("minimum", "≥ {}"), ("maximum", "≤ {}")):
                if key in v:
                    limits.append(label.format(v[key]))
            lim = f" [{', '.join(limits)}]" if limits else ""
            lines.append(f"{indent}{name}: {t}{lim}{' REQUIRED' if req else d}: {v.get('description', '')}".rstrip(": "))
        lines.append(f"  {model.model_fields['action'].default}")
        for k, v in props.items():
            show(k, v)
    return "\n".join(lines)
