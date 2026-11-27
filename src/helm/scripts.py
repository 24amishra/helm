"""Model-written code, run safely.

HELM may write scripts (zsh/bash/python3/osascript) when its vetted actions don't
cover a task. They are code written by a model, so the protections are enforced by the OS, not
promised:

  1. Declared permissions: what the script may WRITE (folders), whether it may use
     the NETWORK, which programs it calls, whether it's a system change.
  2. macOS sandbox (Seatbelt, `sandbox-exec`) enforces them: writes outside the
     declared folders are denied; network is denied unless declared; secrets
     (~/.ssh, Keychains, cloud credentials, browser profiles, Mail/Messages,
     HELM's own data and API key) can't even be READ.
  3. Safety scan: no sudo, no curl|sh, no reading secrets; risky-but-legitimate
     things (launchctl, defaults write, writing to /Applications) are flagged as
     system changes that need your separate OK.
  4. You see the full code, a plain-English purpose, the permissions, and a dry run
     (HELM_DRY_RUN=1, run with ALL writes denied) before anything runs.
  5. Pinned: the approved script's SHA-256 is recorded; a changed file won't run.
  6. Clean environment: API keys/tokens are stripped; timeouts; output logged locally.
  7. Every script has an undo script, run (sandboxed) when you turn it off / undo.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

INTERPRETERS = {"zsh": ["/bin/zsh", "-f"], "bash": ["/bin/bash"], "python3": ["/usr/bin/env", "python3"],
                "osascript": ["/usr/bin/osascript"]}
EXT = {"zsh": "zsh", "bash": "sh", "python3": "py", "osascript": "applescript"}

# Never readable by a HELM script.
SECRET_PATHS = [".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker/config.json", ".netrc", ".npmrc",
                ".pypirc", ".config/gh/hosts.yml", "Library/Keychains", "Library/Cookies",
                "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox",
                "Library/Safari", "Library/Mail", "Library/Messages", "helm/.env", "helm/data"]
# Writable without being declared: shared /tmp, devices, and the run's OWN private temp
# folder (TMPDIR). NOT all of /private/var/folders (other apps' caches live there).
ALWAYS_WRITABLE = ["/private/tmp", "/dev"]
# Allowed write roots outside home (each one is a system change).
SYSTEM_WRITE_ROOTS = ["/opt/homebrew", "/usr/local", "/Applications"]

BLOCK = [
    (r"(^|[;&|\s])sudo\b", "uses sudo"),
    (r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b", "downloads and runs code (curl | sh)"),
    (r"\b(curl|wget)\b[^\n|]*\|\s*python", "downloads and runs code"),
    (r"\beval\s+[\"']?\$\((curl|wget)", "downloads and runs code"),
    (r"\bsecurity\s+(find-generic-password|find-internet-password|dump-keychain|export)", "reads the Keychain"),
    (r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+(/|~|\$HOME|\"\$HOME\")\s*($|[;&|])", "deletes your whole home or disk"),
    (r"\b(diskutil|csrutil|nvram|spctl\s+--master-disable|systemsetup)\b", "changes low-level system settings"),
    (r"\bchmod\s+(-R\s+)?777\b", "makes files writable by everyone"),
    (r"(ANTHROPIC|OPENAI|MEM0)_API_KEY", "touches API keys"),
    (r"\bhistory\b.*\|\s*(curl|nc)\b|\bnc\s+-l", "exfiltration pattern"),
]
FLAG = [
    (r"\blaunchctl\s+(load|bootstrap|enable|submit)", "installs a background job (launchctl)"),
    (r"\bdefaults\s+write\b", "changes a macOS setting (defaults write)"),
    (r"Library/LaunchAgents", "adds a login/background item"),
    (r"\bbrew\s+(install|upgrade|uninstall)", "installs/removes software with Homebrew"),
    (r"\b(npm|pnpm|yarn)\s+(i|install|add)\s+-g\b", "installs a global npm package"),
    (r"\bpip3?\s+install\b(?!.*--user)(?!.*venv)", "installs Python packages"),
    (r"/Applications/", "touches /Applications"),
    (r"\bkillall\b|\bpkill\b", "quits apps"),
]


class ScriptError(RuntimeError):
    pass


ERRORISH = re.compile(r"\b(error|failed|failure|not saved|permission denied|operation not permitted|read-only|"
                      r"could not|couldn't|unable to|fatal|denied|no such file|not found|exception|traceback)\b", re.I)
DENIAL = re.compile(r"Sandbox: (?P<proc>[\w.+-]+)\((?P<pid>\d+)\) deny\(\d+\) (?P<op>[\w-]+) (?P<path>/.*)$")


def collect_denials(t0: float, t1: float, tag: Optional[str] = None, settle: int = 2) -> list[dict]:
    """What macOS's sandbox blocked for THIS run (matched by its tag) between t0 and t1.
    Read from the system log; no admin needed. The log can lag a moment behind the run,
    so an empty answer is re-read (`settle` times): missing a block would mean calling a
    failed step a success."""
    for attempt in range(settle + 1):
        found = _read_denials(t0, t1, tag)
        if found or attempt == settle:
            return found
        time.sleep(0.6)
    return []


def _read_denials(t0: float, t1: float, tag: Optional[str] = None) -> list[dict]:
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    try:
        out = subprocess.run(["/usr/bin/log", "show", "--style", "compact", "--start", fmt(t0 - 1),
                              "--end", fmt(t1 + 2), "--predicate", 'sender == "Sandbox"'],
                             capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return []
    lines = out.splitlines()
    seen, found = set(), []
    for i, line in enumerate(lines):
        m = DENIAL.search(line)
        if not m:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if tag and tag not in line and tag not in nxt:
            continue  # another run's (or another app's) denial
        path = m["path"].strip()
        key = (m["op"], path)
        if key not in seen:
            seen.add(key)
            found.append({"process": m["proc"], "op": m["op"], "path": path})
    return found[:30]


def lint(code: str) -> tuple[list[str], list[str]]:
    """→ (blocking problems, system-change flags)."""
    blocks = sorted({why for pat, why in BLOCK if re.search(pat, code, re.I | re.M)})
    flags = sorted({why for pat, why in FLAG if re.search(pat, code, re.I | re.M)})
    return blocks, flags


def _home() -> Path:
    return Path(os.environ.get("HELM_FILES_HOME", Path.home())).resolve()


def resolve_write_path(p: str) -> Path:
    """Declared write path → absolute path; only inside home or approved system roots."""
    if not p or "\x00" in p:
        raise ScriptError("empty write path")
    path = Path(p.replace("~", str(_home()), 1) if p.startswith("~") else p)
    if not path.is_absolute():
        path = _home() / path
    path = Path(os.path.normpath(path))
    home = _home()
    if path == home:
        raise ScriptError("a script can't get write access to your entire home folder")
    rel_ok = home in path.parents
    sys_ok = any(str(path) == r or str(path).startswith(r + "/") for r in SYSTEM_WRITE_ROOTS)
    if not (rel_ok or sys_ok):
        raise ScriptError(f"write access to {p} isn't allowed")
    for s in SECRET_PATHS:
        sp = home / s
        if path == sp or sp in path.parents or path in sp.parents:
            raise ScriptError(f"write access to {p} would touch protected data")
    return path


def is_file_like(p: Path) -> bool:
    """An existing file, or a not-yet-existing path whose name has an extension (".claude.json")."""
    if p.exists():
        return p.is_file()
    return bool(Path(p.name.lstrip(".")).suffix)


def is_system_path(p: Path) -> bool:
    return any(str(p) == r or str(p).startswith(r + "/") for r in SYSTEM_WRITE_ROOTS)


def sandbox_profile(writes: list[Path], network: bool, dry_run: bool = False,
                    private_tmp: Optional[Path] = None, tag: str = "helmrun") -> str:
    """Seatbelt profile: allow reads except secrets; writes only where declared.
    Every deny carries `tag`, so HELM can tell THIS run's denials apart in the system log."""
    home = _home()
    q = lambda p: json.dumps(str(p))
    msg = f"(with message {q(tag)})"
    lines = ["(version 1)", "(allow default)", f"(deny file-write* {msg})"]
    allowed = [] if dry_run else [str(w) for w in writes]
    scratch = [str(private_tmp.resolve())] if private_tmp else []
    for w in ALWAYS_WRITABLE + scratch + allowed:
        lines.append(f"(allow file-write* (subpath {q(w)}))")
    for w in allowed:
        # A declared FILE (not a folder) also covers the temp/backup/lock files tools write
        # next to it and rename into place (~/.claude.json → ~/.claude.json.tmp.123 → rename).
        # Folders never get this: declaring ".claude" must NOT allow ".claude.json".
        if is_file_like(Path(w)):
            lines.append(f'(allow file-write* (regex {q("^" + re.escape(w) + "([.~][^/]*)?$")}))')
    if private_tmp:  # the approved script itself can't be rewritten mid-run
        lines.append(f'(deny file-write* (regex {q("^" + re.escape(str(private_tmp.resolve())) + "/helm-(script|sandbox)")}) {msg})')
    for s in SECRET_PATHS:
        lines.append(f"(deny file-read* file-write* (subpath {q(home / s)}) {msg})")
        lines.append(f"(deny file-read* file-write* (literal {q(home / s)}) {msg})")
    if not network:
        lines.append(f"(deny network* {msg})")
        lines.append('(allow network* (remote unix-socket))')  # local IPC only
    return "\n".join(lines) + "\n"


SAFE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "SHELL", "TERM")


def clean_env(dry_run: bool, private_tmp: Optional[Path] = None) -> dict:
    env = {k: os.environ[k] for k in SAFE_ENV_KEYS if k in os.environ}
    if private_tmp:
        env["TMPDIR"] = str(private_tmp) + "/"
    env["PATH"] = ":".join(["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", str(_home() / ".local/bin"),
                            "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    env["HOME"] = str(_home())
    env["HELM_DRY_RUN"] = "1" if dry_run else "0"
    env["HOMEBREW_NO_AUTO_UPDATE"] = "1"      # small disks: no surprise multi-GB brew updates
    env["HOMEBREW_NO_INSTALL_CLEANUP"] = "0"
    return env


def sha256(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@dataclass
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False

    denials: list = None            # what macOS's sandbox blocked during the run

    @property
    def ok(self) -> bool:
        """Exited cleanly AND nothing was blocked. (Callers also run the step's verify check.)"""
        return self.exit_code == 0 and not self.timed_out and not self.denials

    def suspicious(self) -> list[str]:
        """Output lines that look like an error even though the exit code was 0."""
        return [l.strip() for l in (self.stdout + "\n" + self.stderr).splitlines()
                if ERRORISH.search(l)][:12]

    def tail(self, n: int = 1200) -> str:
        out = (self.stdout + ("\n" + self.stderr if self.stderr.strip() else "")).strip()
        return out[-n:]


def describe_sandbox(writes: list[str], network: bool, dry_run: bool) -> str:
    """One line, for the person: what this run may do."""
    if dry_run:
        w = "nothing (dry run)"
    else:
        w = ", ".join((str(resolve_write_path(x)).replace(str(_home()), "~")) for x in writes) or "nothing"
    return f"may write: {w} · internet: {'on' if network else 'off'} · secrets: unreadable"


def run_code(language: str, code: str, *, writes: list[str], network: bool, timeout_s: int,
             cwd: Optional[str] = None, dry_run: bool = False, expected_sha: Optional[str] = None,
             workdir: Optional[Path] = None, on_output=None) -> RunResult:
    """Run code in the sandbox. Re-lints and checks the pinned hash every time."""
    if language not in INTERPRETERS:
        raise ScriptError(f"unsupported language {language}")
    if expected_sha is not None and sha256(code) != expected_sha:
        raise ScriptError("this script changed since you approved it; HELM won't run it")
    blocks, _ = lint(code)
    if blocks:
        raise ScriptError("blocked by HELM's safety scan: " + "; ".join(blocks))
    paths = [resolve_write_path(w) for w in writes]
    import tempfile
    # The script file and sandbox profile live in the run's own private temp folder:
    # readable inside the sandbox (unlike ~/helm/data, which scripts must never read).
    # `workdir` is only HELM's place for logs/snapshots and is never handed to the script.
    if workdir is not None:
        workdir.mkdir(parents=True, exist_ok=True)
    private_tmp = Path(tempfile.mkdtemp(prefix="helm-run-"))       # the script's own scratch space
    script = private_tmp / f"helm-script-{sha256(code)[:12]}.{EXT[language]}"
    script.write_text(code, encoding="utf-8")
    profile = private_tmp / f"helm-sandbox{'-dry' if dry_run else ''}.sb"
    tag = f"helmrun-{private_tmp.name}"
    profile.write_text(sandbox_profile(paths, network, dry_run, private_tmp, tag), encoding="utf-8")
    run_cwd = str(resolve_write_path(cwd)) if cwd and not dry_run else str(_home())
    if cwd and dry_run:
        c = Path(cwd.replace("~", str(_home()), 1)) if cwd.startswith("~") else (_home() / cwd if not cwd.startswith("/") else Path(cwd))
        run_cwd = str(c) if c.is_dir() else str(_home())
    t0 = time.time()
    lines: list[str] = []
    try:
        import threading
        proc = subprocess.Popen(["/usr/bin/sandbox-exec", "-f", str(profile), *INTERPRETERS[language], str(script)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                env=clean_env(dry_run, private_tmp), cwd=run_cwd)

        def pump():
            for line in proc.stdout:          # live, line by line (stdout + stderr, in order)
                lines.append(line)
                if on_output:
                    try:
                        on_output(line.rstrip("\n"))
                    except Exception:
                        pass
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            code_ = proc.wait(timeout=timeout_s)
            timed_out = False
        except subprocess.TimeoutExpired:
            proc.kill()
            code_, timed_out = 124, True
        reader.join(timeout=2)
        t1 = time.time()
        out = "".join(lines)[-20000:]
        denials = [] if dry_run else collect_denials(t0, t1, tag)
        return RunResult(code_, out, f"timed out after {timeout_s}s" if timed_out else "", t1 - t0,
                         timed_out=timed_out, denials=denials)
    finally:
        import shutil
        for f in (script, profile):
            try:
                f.unlink()
            except OSError:
                pass
        shutil.rmtree(private_tmp, ignore_errors=True)


# ---- interactive steps in Terminal -------------------------------------------------------

def open_in_terminal(command: str, title: str, workdir: Path) -> Path:
    """Write a .command file and open it in Terminal, where YOU see and answer prompts.
    (Not sandboxed: it's interactive and in front of you; still safety-scanned.)"""
    blocks, _ = lint(command)
    if blocks:
        raise ScriptError("blocked by HELM's safety scan: " + "; ".join(blocks))
    workdir.mkdir(parents=True, exist_ok=True)
    f = workdir / f"helm-{sha256(command)[:10]}.command"
    banner = title.replace("'", "’")
    f.write_text("#!/bin/zsh\n"
                 f"echo '── HELM: {banner} ──'\n"
                 "echo 'Follow the prompts below. Close this window when it says Done.'\necho\n"
                 f"{command}\n"
                 "echo\necho '── Done. You can close this window and click “I’ve done it” in HELM. ──'\n",
                 encoding="utf-8")
    f.chmod(0o700)
    subprocess.run(["open", "-a", "Terminal", str(f)], check=False)
    return f


# ---- one-click undo: file snapshots around every script run -----------------------------

SNAPSHOT_BUDGET_MB = 200     # per run; bigger files are noted but not copied (the undo script covers them)
SNAPSHOT_MAX_FILES = 5000
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".cache", "DerivedData"}


def _walk(root: Path):
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            yield Path(dirpath) / f


def _fingerprint(p: Path) -> Optional[tuple]:
    try:
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def snapshot(writes: list[str], dest: Path) -> dict:
    """Before a script runs: copy existing files under its declared HOME folders.
    System folders (/opt/homebrew…) aren't copied: their undo is the undo script."""
    import shutil
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {"roots": [], "files": {}, "skipped_large": [], "budget_hit": False}
    used, budget = 0, SNAPSHOT_BUDGET_MB * 1_000_000
    for w in writes:
        root = resolve_write_path(w)
        if is_system_path(root):
            continue
        manifest["roots"].append(str(root))
        for f in _walk(root):
            if len(manifest["files"]) >= SNAPSHOT_MAX_FILES:
                manifest["budget_hit"] = True
                break
            fp = _fingerprint(f)
            if fp is None:
                continue
            if used + fp[0] > budget:
                manifest["skipped_large"].append(str(f))
                manifest["budget_hit"] = True
                continue
            copy = dest / f"{len(manifest['files']):05d}"
            try:
                shutil.copy2(f, copy)
            except OSError:
                continue
            used += fp[0]
            manifest["files"][str(f)] = {"copy": str(copy), "fp": list(fp)}
    (dest / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def changes_since(manifest: dict) -> dict:
    """After a run: what the script created, modified, deleted (under snapshotted roots)."""
    created, modified, deleted = [], [], []
    seen = set()
    for root in manifest["roots"]:
        for f in _walk(Path(root)):
            seen.add(str(f))
            before = manifest["files"].get(str(f))
            if before is None:
                created.append(str(f))
            elif list(_fingerprint(f) or ()) != before["fp"]:
                modified.append(str(f))
    for f in manifest["files"]:
        if f not in seen:
            deleted.append(f)
    return {"created": created, "modified": modified, "deleted": deleted}


def restore(manifest: dict, changes: dict) -> dict:
    """Undo a run's file changes: delete what it created, put back what it changed/deleted."""
    import shutil
    done = {"removed": 0, "restored": 0, "failed": []}
    for f in sorted(changes.get("created", []), key=len, reverse=True):
        try:
            Path(f).unlink()
            done["removed"] += 1
        except OSError as e:
            done["failed"].append(f"{f}: {e.strerror}")
    for f in changes.get("modified", []) + changes.get("deleted", []):
        src = manifest["files"].get(f, {}).get("copy")
        if not src:
            done["failed"].append(f"{f}: no snapshot (too large)")
            continue
        try:
            Path(f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, f)
            done["restored"] += 1
        except OSError as e:
            done["failed"].append(f"{f}: {e.strerror}")
    # remove empty folders the script created
    for root in manifest["roots"]:
        r = Path(root)
        if r.is_dir():
            for d in sorted((p for p in r.rglob("*") if p.is_dir()), key=lambda p: len(str(p)), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
    return done
