"""Where your automations' code lives: a readable copy of every automation, on disk.

    ~/helm/data/automations/<id>-<name>/
        README.md            what it does, when it runs, every step, what it touches, how to undo
        step1.zsh            each script step (and step1.undo.zsh, step1.check.zsh)
        step2.terminal.zsh   commands HELM opens in Terminal for you
        spec.json            the exact automation HELM installed

These files are a copy for you to read (or open in your editor). HELM runs the
SHA-256-pinned copy it showed you before you approved; editing these changes nothing.
They're refreshed when a fix is applied and kept (marked undone) after an undo.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

EXT = {"zsh": "zsh", "bash": "sh", "python3": "py", "osascript": "applescript"}


def root() -> Path:
    from .config import Config

    return Config().data_dir / "automations"


def folder_for(aid: int, title: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "automation"
    existing = sorted(root().glob(f"{aid}-*")) if root().exists() else []
    return existing[0] if existing else root() / f"{aid}-{slug}"


def _tilde(p: Path | str) -> str:
    s = str(p)
    home = str(Path.home())
    return "~" + s[len(home) :] if s.startswith(home) else s


def footprint(spec) -> list[dict]:
    """Everything outside HELM this automation can touch, in plain words."""
    from . import actions as A

    out: list[dict] = []
    for i, s in enumerate(spec.steps, 1):
        if s.action == "script":
            out += [
                {
                    "step": i,
                    "what": "may change",
                    "path": w if w.startswith("/") else f"~/{w}",
                }
                for w in s.perms.writes
            ]
        elif s.action == "move_files_rule":
            out.append(
                {"step": i, "what": "moves files", "path": f"~/{s.source} → ~/{s.dest}"}
            )
        elif s.action == "shell_alias":
            out.append(
                {"step": i, "what": "terminal alias", "path": f"~/{A.ALIAS_FILE}"}
            )
        elif s.action in ("reminder", "create_note", "calendar_block"):
            app = {
                "reminder": "Reminders",
                "create_note": "Notes",
                "calendar_block": "Calendar",
            }[s.action]
            out.append({"step": i, "what": f"adds to {app}", "path": f"“{s.title}”"})
        elif s.action == "open_folder":
            out.append({"step": i, "what": "opens", "path": f"~/{s.folder}"})
    return out


def _readme(aid: int, spec, note: str) -> str:
    from .automations import describe_step, plan

    lines = [
        f"# {spec.title}",
        "",
        f"HELM automation #{aid}. {spec.description}".rstrip(),
        "",
    ]
    if note:
        lines += [f"> {note}", ""]
    lines += [
        "## What it does",
        "",
        *[f"- {line}" for line in plan(spec).lines],
        "",
        "## Steps",
        "",
    ]
    for i, s in enumerate(spec.steps, 1):
        if s.action == "script":
            lines.append(f"{i}. **HELM runs** `step{i}.{EXT[s.language]}`: {s.purpose}")
            lines.append(
                f"   Undo: `step{i}.undo.{EXT[s.language]}`"
                + (f" · Check: `step{i}.check.zsh`" if s.verify else "")
            )
        elif s.action == "run_in_terminal":
            lines.append(
                f"{i}. **You, in Terminal** (`step{i}.terminal.zsh`): {s.purpose}"
            )
        elif s.action == "manual":
            lines.append(
                f"{i}. **You do**: {s.instruction}"
                + (f" (HELM checks: `{s.verify.code}`)" if s.verify else "")
            )
        else:
            lines.append(
                f"{i}. {describe_step(s) if s.action not in ('move_files_rule', 'shell_alias') else s.action}"
            )
    fp = footprint(spec)
    if fp:
        lines += [
            "",
            "## What it touches on your Mac",
            "",
            *[f"- step {f['step']}: {f['what']} `{f['path']}`" for f in fp],
        ]
    lines += [
        "",
        "## Undo",
        "",
        "HELM → My automations → **Undo everything**. It restores files it changed, runs the undo",
        "scripts, moves files back and removes reminders/notes/events it created.",
        "",
        "_This folder is a readable copy. HELM runs the SHA-256-pinned copy you approved;",
        "editing these files changes nothing._",
        "",
    ]
    return "\n".join(lines)


def export(aid: int, spec, note: str = "") -> Path:
    """Write (or refresh) the readable copy of an automation. Returns its folder."""
    d = folder_for(aid, spec.title)
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("step*"):
        old.unlink()
    for i, s in enumerate(spec.steps, 1):
        if s.action == "script":
            ext = EXT[s.language]
            (d / f"step{i}.{ext}").write_text(s.code, encoding="utf-8")
            (d / f"step{i}.undo.{ext}").write_text(s.undo_code, encoding="utf-8")
        elif s.action == "run_in_terminal":
            (d / f"step{i}.terminal.zsh").write_text(s.command + "\n", encoding="utf-8")
        check = getattr(s, "verify", None)
        if check is not None:
            (d / f"step{i}.check.{EXT[check.language]}").write_text(
                check.code + "\n", encoding="utf-8"
            )
    (d / "spec.json").write_text(
        json.dumps(spec.model_dump(), indent=2), encoding="utf-8"
    )
    (d / "README.md").write_text(_readme(aid, spec, note), encoding="utf-8")
    return d


def mark(aid: int, spec, note: str) -> Path | None:
    try:
        return export(aid, spec, note=f"{note} ({time.strftime('%Y-%m-%d %H:%M')})")
    except OSError:
        return None


def where(aid: int, spec) -> dict:
    d = folder_for(aid, spec.title)
    files = sorted(p.name for p in d.iterdir()) if d.exists() else []
    return {
        "folder": _tilde(d),
        "abs": str(d),
        "files": files,
        "footprint": footprint(spec),
    }


def helm_source() -> dict:
    """Where HELM's own code lives (this install)."""
    import helm

    pkg = Path(helm.__file__).resolve().parent
    repo = pkg.parent.parent if pkg.parent.name == "src" else pkg
    from .config import Config

    return {
        "repo": _tilde(repo),
        "repo_abs": str(repo),
        "package": _tilde(pkg),
        "data": _tilde(Config().data_dir),
    }
