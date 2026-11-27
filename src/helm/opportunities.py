"""Opportunities: things HELM can set up for you, found from what's on your Mac.

The audit (and every session end) asks: which services do you use (installed apps,
your top apps, sites you visit in Chrome), and which AI tools you have (Claude Code,
the Claude app) aren't connected to them yet? Each gap becomes a recommendation
HELM can build end to end, e.g. "Connect Notion to Claude Code" (an MCP server,
added, signed in, and checked as really connected).

Deterministic and local: signals come from the system profile, your profile, local
session summaries and the *names* of MCP servers already in ~/.claude.json (never their
settings or tokens). Every rec is approve/deny like any other; HELM builds it only
when you click Set it up. Works without Claude: each has an offline template.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .consultant import score

# Services with an official remote MCP server Claude Code can sign in to (OAuth).
SERVICES = {
    "notion": {
        "label": "Notion",
        "apps": ["Notion"],
        "domains": ["notion.so", "notion.site", "notion.com"],
        "url": "https://mcp.notion.com/mcp",
        "transport": "http",
        "does": "search your pages, read your docs and create or update pages and databases",
    },
    "linear": {
        "label": "Linear",
        "apps": ["Linear"],
        "domains": ["linear.app"],
        "url": "https://mcp.linear.app/mcp",
        "transport": "http",
        "does": "read, create and update your issues and projects",
    },
    "sentry": {
        "label": "Sentry",
        "apps": [],
        "domains": ["sentry.io"],
        "url": "https://mcp.sentry.dev/mcp",
        "transport": "http",
        "does": "look up errors and their stack traces while fixing bugs",
    },
    "figma": {
        "label": "Figma",
        "apps": ["Figma"],
        "domains": ["figma.com"],
        "url": "https://mcp.figma.com/mcp",
        "transport": "http",
        "does": "read your designs (layout, components, styles) to build them in code",
    },
    "atlassian": {
        "label": "Jira & Confluence",
        "apps": [],
        "domains": ["atlassian.net"],
        "url": "https://mcp.atlassian.com/v1/sse",
        "transport": "sse",
        "does": "read and update Jira issues and Confluence pages",
    },
}


def _claude_code_servers(home: Path) -> set[str]:
    """Names (only) of MCP servers already configured for Claude Code."""
    p = home / ".claude.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(d, dict):
        return set()
    names = set((d.get("mcpServers") or {}).keys())
    for proj in (d.get("projects") or {}).values():
        if isinstance(proj, dict):
            names |= set((proj.get("mcpServers") or {}).keys())
    return {n.lower() for n in names}


def _recent_domains(conn: sqlite3.Connection, sessions: int = 10) -> set[str]:
    out = set()
    for (summ,) in conn.execute(
        "SELECT summary FROM session_analyses ORDER BY session_id DESC LIMIT ?",
        (sessions,),
    ):
        try:
            doms = (json.loads(summ).get("chrome") or {}).get("domains", [])
        except (ValueError, AttributeError):
            doms = []  # an unreadable old summary just contributes nothing
        out |= {str(d.get("domain", "")).lower() for d in doms if isinstance(d, dict)}
    return out


def signals(
    conn: sqlite3.Connection, sysprof: dict, top_apps: list[str], home: Path
) -> dict:
    tools = sysprof.get("tools") or {}
    apps = {a.lower() for a in (sysprof.get("apps") or [])} | {
        a.lower() for a in top_apps
    }
    return {
        "apps": apps,
        "domains": _recent_domains(conn),
        "claude_cli": bool(tools.get("claude")),
        "gh": bool(tools.get("gh")),
        "brew": bool(tools.get("brew")),
        "claude_app": "claude" in apps,
        "servers": _claude_code_servers(home),
    }


def _uses(service: dict, sig: dict) -> str | None:
    for a in service["apps"]:
        if a.lower() in sig["apps"]:
            return f"you have the {a} app"
    for d in service["domains"]:
        if any(x == d or x.endswith("." + d) for x in sig["domains"]):
            return f"you use {service['label']} in Chrome"
    return None


GITHUB = {"label": "GitHub", "apps": ["GitHub Desktop"], "domains": ["github.com"]}


def find(sig: dict) -> list[dict]:
    out = []
    gh_why = _uses(GITHUB, sig)
    if gh_why and sig["claude_cli"] and not sig.get("gh", True) and sig.get("brew"):
        out.append(
            {
                "id": "claude_code_gh:github",
                "service": "github",
                "tool": "Claude Code",
                "title": "Let Claude Code work with your GitHub",
                "why": f"{gh_why[0].upper() + gh_why[1:]} and use Claude Code, but GitHub's own command-line "
                "tool isn't installed. With it, Claude can open pull requests, read issues and check builds for "
                "you. HELM installs it, you sign in once in the browser, and HELM checks you're signed in.",
                "minutes_per_week": 30,
                "setup_minutes": 4,
            }
        )
    for key, sv in SERVICES.items():
        why_use = _uses(sv, sig)
        if not why_use:
            continue
        if sig["claude_cli"] and key not in sig["servers"]:
            out.append(
                {
                    "id": f"claude_code_mcp:{key}",
                    "service": key,
                    "tool": "Claude Code",
                    "title": f"Connect {sv['label']} to Claude Code",
                    "why": f"{why_use[0].upper() + why_use[1:]} and Claude Code is installed, but they aren't "
                    f"connected. Once connected, Claude can {sv['does']} for you. HELM adds the "
                    f"connection, opens the sign-in, and checks it really works.",
                    "minutes_per_week": 30,
                    "setup_minutes": 3,
                }
            )
        elif sig["claude_app"] and not sig["claude_cli"]:
            out.append(
                {
                    "id": f"claude_app_connector:{key}",
                    "service": key,
                    "tool": "the Claude app",
                    "title": f"Connect {sv['label']} to the Claude app",
                    "why": f"{why_use[0].upper() + why_use[1:]} and you have the Claude app. Connected, "
                    f"Claude can {sv['does']}. HELM walks you through it in a minute.",
                    "minutes_per_week": 20,
                    "setup_minutes": 2,
                }
            )
    return out


def _known(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT json_extract(details, '$.opportunity') FROM recommendations "
            "WHERE json_extract(details, '$.opportunity') IS NOT NULL"
        )
    }


def generate(
    conn: sqlite3.Connection, session_id: int, sig: dict, now: float | None = None
) -> list[int]:
    """New opportunities → recommendations (each one only ever offered once)."""
    now = time.time() if now is None else now
    known, ids = _known(conn), []
    for o in find(sig):
        if o["id"] in known:
            continue
        sv = SERVICES.get(o["service"]) or {
            **GITHUB,
            "url": "https://cli.github.com",
            "transport": "cli",
        }
        did = conn.execute(
            "INSERT INTO detections (session_id, recipe_id, confidence, minutes_per_week, evidence, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                session_id,
                f"opportunity:{o['id']}",
                0.8,
                o["minutes_per_week"],
                json.dumps({"opportunity": o["id"]}),
                now,
            ),
        ).lastrowid
        goal = (
            "Install GitHub's CLI (gh) with Homebrew, have the person sign in with `gh auth login --web`, "
            "and prove it with `gh auth status`."
            if o["id"].startswith("claude_code_gh")
            else f"Connect {sv['label']} to {o['tool']}: add {sv['label']}'s official MCP server "
            f"({sv['url']}, {sv['transport']} transport) for this person (user scope), then have them sign "
            f"in, then prove it's connected."
            if o["tool"] == "Claude Code"
            else f"Guide the person to connect {sv['label']} in the Claude app (Settings → Connectors)."
        )
        details = {
            "title": o["title"],
            "category": "ai_assistant",
            "what_it_is": o["title"],
            "why_for_you": o["why"],
            "setup_steps": ["Click Set it up: HELM does it and checks it worked."],
            "build_goal": goal,
            "setup_minutes": o["setup_minutes"],
            "minutes_saved_per_week": o["minutes_per_week"],
            "confidence": 0.8,
            "cost": "free",
            "data_leaves_mac": True,
            "sources": [sv["url"]],
            "based_on": "observed_session",
            "evidence": o["why"],
            "evidence_refs": ["system"],
            "session_id": session_id,
            "generator": "audit",
            "opportunity": o["id"],
            "helm_can_set_up": True,
        }
        ids.append(
            conn.execute(
                "INSERT INTO recommendations (source, detection_id, text, score, created_at, details)"
                " VALUES ('observed', ?, ?, ?, ?, ?)",
                (
                    did,
                    o["why"],
                    score(0.8, o["minutes_per_week"], o["setup_minutes"]),
                    now,
                    json.dumps(details),
                ),
            ).lastrowid
        )
    return ids


def template(opportunity: str) -> dict | None:
    """Offline design for an opportunity (used when Claude isn't available)."""
    kind, _, key = opportunity.partition(":")
    if kind == "claude_code_gh":
        return _gh_template()
    sv = SERVICES.get(key)
    if sv is None:
        return None
    if kind == "claude_code_mcp":
        add = f"claude mcp add --transport {sv['transport']} --scope user {key} {sv['url']}"
        connected = (
            f"claude mcp list 2>/dev/null | grep -i '^{key}:' | grep -q 'Connected'"
        )
        return {
            "title": f"Connect {sv['label']} to Claude Code",
            "trigger": {"type": "once"},
            "description": f"Adds {sv['label']}'s official MCP server to Claude Code, you sign in once, and HELM "
            f"checks Claude can really reach it.",
            "steps": [
                {
                    "action": "script",
                    "purpose": f"Add {sv['label']} to Claude Code's MCP servers (your user settings)",
                    "language": "zsh",
                    "code": f'if grep -q \'"{key}"\' "$HOME/.claude.json" 2>/dev/null; then\n'
                    f'  echo "{sv["label"]} is already added"; exit 0\nfi\n'
                    f'if [[ -n "$HELM_DRY_RUN" ]]; then echo "would run: {add}"; exit 0; fi\n{add}\n',
                    "undo_code": f"claude mcp remove --scope user {key} || true\n",
                    "perms": {
                        "writes": [".claude.json", ".claude"],
                        "network": False,
                        "programs": ["claude"],
                    },
                    "verify": {
                        "language": "zsh",
                        "code": f'grep -q \'"{key}"\' "$HOME/.claude.json"',
                    },
                },
                {
                    "action": "run_in_terminal",
                    "purpose": f"Sign in to {sv['label']}: in the Claude window that opens, type /mcp, pick {key}, "
                    f"choose Authenticate and approve in your browser. Then close it and come back.",
                    "command": "claude",
                    "verify": {"language": "zsh", "code": connected, "network": True},
                },
            ],
            "baseline_seconds_per_run": 900,
            "built_by": "template",
        }
    if kind == "claude_app_connector":
        return {
            "title": f"Connect {sv['label']} to the Claude app",
            "trigger": {"type": "once"},
            "steps": [
                {"action": "open_apps", "apps": ["Claude"]},
                {
                    "action": "manual",
                    "instruction": f"In Claude, open Settings → Connectors, find {sv['label']} "
                    f"(Browse connectors if it isn't listed) and click Connect.",
                },
                {
                    "action": "manual",
                    "instruction": f"Approve access in the {sv['label']} window that opens, then "
                    f"come back here.",
                },
            ],
            "baseline_seconds_per_run": 600,
            "built_by": "template",
        }
    return None


def _gh_template() -> dict:
    return {
        "title": "Let Claude Code work with your GitHub",
        "trigger": {"type": "once"},
        "description": "Installs GitHub's command-line tool, you sign in once, HELM checks it.",
        "steps": [
            {
                "action": "script",
                "purpose": "Install GitHub's command-line tool (gh) with Homebrew",
                "language": "zsh",
                "code": 'if command -v gh >/dev/null; then echo "gh is already installed"; exit 0; fi\n'
                'if [[ -n "$HELM_DRY_RUN" ]]; then echo "would run: brew install gh"; exit 0; fi\n'
                "brew install gh && brew cleanup gh\n",
                "undo_code": "brew uninstall gh || true\n",
                "perms": {
                    "writes": [
                        "/opt/homebrew",
                        "Library/Caches/Homebrew",
                        "Library/Logs/Homebrew",
                    ],
                    "network": True,
                    "network_why": "downloads gh from Homebrew",
                    "programs": ["brew"],
                },
                "timeout_s": 600,
                "verify": {"language": "zsh", "code": "command -v gh"},
            },
            {
                "action": "run_in_terminal",
                "purpose": "Sign in to GitHub: press Enter to open the browser, approve, then come back.",
                "command": "gh auth login --web --git-protocol https",
                "verify": {
                    "language": "zsh",
                    "code": "gh auth status",
                    "network": True,
                },
            },
        ],
        "baseline_seconds_per_run": 900,
        "built_by": "template",
    }
