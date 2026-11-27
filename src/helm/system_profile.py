"""System profile: what THIS Mac can do, so Claude designs solutions that fit it.

Collected locally, cached in ~/helm/system_profile.json (refreshed daily or on
demand). What goes to Claude when it builds an automation (shown in the preview):
macOS version, chip/RAM/free disk, installed app NAMES, default browser, available
tools, permissions Helm has, how many Shortcuts exist (names only if
`share_shortcut_names`), and the top-level folder names of Downloads/Desktop/
Documents (needed to choose real destinations).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

APP_DIRS = ("/Applications", "/System/Applications", "/Applications/Utilities",
            "/System/Applications/Utilities", "~/Applications")
TOOLS = ("brew", "python3", "node", "npm", "npx", "git", "gh", "docker", "n8n", "ollama", "shortcuts", "osascript",
         "claude", "code")
MAX_AGE_S = 24 * 3600


def _run(cmd: list[str], timeout: float = 15) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def installed_apps() -> list[str]:
    names = set()
    for d in APP_DIRS:
        p = Path(d).expanduser()
        try:
            for e in os.scandir(p):
                if e.name.endswith(".app"):
                    names.add(e.name[:-4])
        except OSError:
            continue
    return sorted(names)


def default_browser() -> Optional[str]:
    try:
        from AppKit import NSURL, NSWorkspace
        u = NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(NSURL.URLWithString_("https://example.com"))
        return Path(u.path()).stem if u else None
    except Exception:
        return None


def shortcut_names() -> list[str]:
    out = _run(["shortcuts", "list"], timeout=20)
    return [l.strip() for l in out.splitlines() if l.strip()]


def folder_names(home: Path) -> dict[str, list[str]]:
    out = {}
    for root in ("Downloads", "Desktop", "Documents"):
        try:
            out[root] = sorted(e.name for e in os.scandir(home / root)
                               if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")
                               and not e.name.endswith(".app"))[:40]
        except OSError:
            out[root] = None  # not readable (permission) or missing
    return out


def permissions(home: Path) -> dict:
    perms = {}
    try:
        from . import macos
        perms["accessibility"] = macos.accessibility_trusted()
    except Exception:
        perms["accessibility"] = None
    for root in ("Downloads", "Desktop", "Documents"):
        try:
            os.listdir(home / root)
            perms[f"files_{root.lower()}"] = True
        except OSError:
            perms[f"files_{root.lower()}"] = False
    return perms


def collect(home: Optional[Path] = None) -> dict:
    home = home or Path.home()
    ram = _run(["sysctl", "-n", "hw.memsize"])
    disk = shutil.disk_usage(str(home))
    return {
        "collected_at": time.time(),
        "macos": _run(["sw_vers", "-productVersion"]),
        "chip": _run(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "model": _run(["sysctl", "-n", "hw.model"]),
        "ram_gb": round(int(ram) / 2**30) if ram.isdigit() else None,
        "free_disk_gb": round(disk.free / 1e9, 1),
        "default_browser": default_browser(),
        "shell": Path(os.environ.get("SHELL", "/bin/zsh")).name,
        "tools": {t: bool(shutil.which(t)) for t in TOOLS},
        "apps": installed_apps(),
        "shortcuts": shortcut_names(),
        "folders": folder_names(home),
        "permissions": permissions(home),
    }


def cache_path(helm_home: Path) -> Path:
    return helm_home / "system_profile.json"


def load(helm_home: Path, refresh: bool = False, home: Optional[Path] = None) -> dict:
    p = cache_path(helm_home)
    if not refresh and p.exists():
        try:
            prof = json.loads(p.read_text(encoding="utf-8"))
            if time.time() - prof.get("collected_at", 0) < MAX_AGE_S:
                return prof
        except Exception:
            pass
    prof = collect(home)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(prof, indent=1), encoding="utf-8")
    tmp.replace(p)
    return prof


def for_builder(prof: dict, share_shortcut_names: bool = False) -> dict:
    """The slice Claude sees when building (shown in the preview before sending)."""
    g = prof.get
    return {
        "macos": g("macos"), "chip": g("chip"), "ram_gb": g("ram_gb"),
        "free_disk_gb": g("free_disk_gb"), "default_browser": g("default_browser"),
        "shell": g("shell"), "tools": {k: v for k, v in (g("tools") or {}).items() if v},
        "installed_apps": g("apps") or [],
        "shortcuts": (g("shortcuts") or []) if share_shortcut_names else {"count": len(g("shortcuts") or [])},
        "folders": dict(g("folders") or {}),
        "helm_permissions": g("permissions") or {},
        "claude_code_mcp_servers": sorted(_mcp_names()),   # names only: what's already connected
    }


def _mcp_names() -> set:
    from .opportunities import _claude_code_servers
    return _claude_code_servers(Path.home())
