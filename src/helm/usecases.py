"""Real-world use-cases from n8n's public template library.

    n8n search (generic app names only) ─► normalize + sanitize ─► ~/helm/techniques/usecases.json
                                                                        │
    your apps + session evidence ─────────────► local match ──► "real_world_examples" in agent context

* Privacy: queries use a FIXED list of common app names, never your profile or
  activity. Matching to you happens locally.
* Metadata only: name, short description, the apps a workflow connects, an
  "uses AI" flag, view count, link back to n8n.io. Workflow JSON is not copied.
* Untrusted text: titles/descriptions are community-written. They're stripped of
  markup/links, length-capped, and given to the agent as data (the system prompt
  says so); they can't ground a recommendation on their own.
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

API = "https://api.n8n.io/api/templates/search"
USER_AGENT = "helm-usecase-import/0.1"   # generic: no personal info
MAX_ITEMS = 4000
TOP_K = 8

# Search terms: common consumer / small-business / professional apps. Fixed list.
SEARCH_APPS = [
    "gmail", "google sheets", "google calendar", "google drive", "google docs", "google forms",
    "outlook", "microsoft excel", "slack", "notion", "airtable", "trello", "asana", "todoist",
    "shopify", "stripe", "quickbooks", "hubspot", "typeform", "calendly", "zoom", "dropbox",
    "whatsapp", "telegram", "discord", "github",
]

# n8n node display name (lowercased, prefix match) → (canonical app, Helm category)
APP_MAP = {
    "gmail": ("Gmail", "email"), "microsoft outlook": ("Outlook", "email"), "email": ("Email", "email"),
    "google sheets": ("Google Sheets", "spreadsheets"), "microsoft excel": ("Excel", "spreadsheets"),
    "airtable": ("Airtable", "spreadsheets"), "google calendar": ("Google Calendar", "calendar"),
    "calendly": ("Calendly", "calendar"), "google drive": ("Google Drive", "files"),
    "dropbox": ("Dropbox", "files"), "google docs": ("Google Docs", "documents"),
    "notion": ("Notion", "notes"), "google forms": ("Google Forms", "forms"), "typeform": ("Typeform", "forms"),
    "slack": ("Slack", "communication"), "discord": ("Discord", "communication"),
    "telegram": ("Telegram", "communication"), "whatsapp": ("WhatsApp", "communication"),
    "zoom": ("Zoom", "communication"), "trello": ("Trello", "tasks"), "asana": ("Asana", "tasks"),
    "todoist": ("Todoist", "tasks"), "shopify": ("Shopify", "finance"), "stripe": ("Stripe", "finance"),
    "quickbooks": ("QuickBooks", "finance"), "hubspot": ("HubSpot", "crm"), "github": ("GitHub", "developer-tools"),
}
AI_HINTS = ("ai agent", "chat model", "openai", "anthropic", "gemini", "claude", "llm", "mistral")
CATEGORY_SIGNALS = {"email": "email_heavy", "spreadsheets": "spreadsheet_heavy", "communication": "communication",
                    "documents": "docs_writing", "developer-tools": "coding", "forms": "spreadsheet_heavy"}

# Chrome domain/page type you visited → app name (so web-app users match too)
DOMAIN_APPS = {
    ("docs.google.com", "sheet-edit"): "Google Sheets", ("docs.google.com", "doc-edit"): "Google Docs",
    ("docs.google.com", "form"): "Google Forms", "calendar.google.com": "Google Calendar",
    "drive.google.com": "Google Drive", "notion.so": "Notion", "airtable.com": "Airtable",
    "trello.com": "Trello", "app.asana.com": "Asana", "github.com": "GitHub", "app.slack.com": "Slack",
    "discord.com": "Discord", "web.whatsapp.com": "WhatsApp", "admin.shopify.com": "Shopify",
    "dashboard.stripe.com": "Stripe", "app.hubspot.com": "HubSpot", "calendly.com": "Calendly",
    "dropbox.com": "Dropbox", "outlook.office.com": "Outlook",
}
DESKTOP_APPS = {"Slack": "Slack", "Notion": "Notion", "Microsoft Excel": "Excel", "Microsoft Outlook": "Outlook",
                "zoom.us": "Zoom", "Discord": "Discord", "Telegram": "Telegram", "WhatsApp": "WhatsApp",
                "Dropbox": "Dropbox"}

_MD = re.compile(r"(\[([^\]]*)\]\([^)]*\))|(https?://\S+)|[#*_`>|~]+")
_WS = re.compile(r"\s+")


def clean_text(s: str, limit: int) -> str:
    """Community text → plain, short, link-free."""
    s = _MD.sub(lambda m: m.group(2) or " ", s or "")
    s = _WS.sub(" ", s).strip()
    return s[:limit].rstrip() + ("…" if len(s) > limit else "")


def normalize(w: dict) -> Optional[dict]:
    try:
        wid = int(w["id"])
    except (KeyError, TypeError, ValueError):
        return None
    apps, cats, ai = [], set(), False
    for n in w.get("nodes") or []:
        name = str(n.get("displayName") or "").lower()
        if any(h in name for h in AI_HINTS):
            ai = True
        for key, (app, cat) in APP_MAP.items():
            if name.startswith(key) and app not in apps:
                apps.append(app)
                cats.add(cat)
    if not apps:
        return None  # only generic nodes (HTTP, Code…): not a consumer use-case
    signals = {CATEGORY_SIGNALS[c] for c in cats if c in CATEGORY_SIGNALS}
    if len(apps) >= 2:
        signals.add("copy_between_apps")  # it moves data between apps a person would otherwise bridge by hand
    return {"id": f"n8n-{wid}", "title": clean_text(str(w.get("name") or ""), 140),
            "description": clean_text(str(w.get("description") or ""), 220),
            "apps": apps, "categories": sorted(cats), "signals": sorted(signals), "uses_ai": ai,
            "views": int(w.get("totalViews") or 0), "created": str(w.get("createdAt") or "")[:10],
            "url": f"https://n8n.io/workflows/{wid}", "source": "n8n"}


def http_fetch(term: str, page: int, rows: int) -> dict:
    q = urllib.parse.urlencode({"search": term, "rows": rows, "page": page})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def store_path(home: Path) -> Path:
    return home / "techniques" / "usecases.json"


def load(home: Path) -> list[dict]:
    p = store_path(home)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("items", [])
    except Exception:
        return []  # a corrupt file never breaks the agent


def import_usecases(home: Path, fetch: Callable[[str, int, int], dict] = http_fetch,
                    terms: list[str] = SEARCH_APPS, pages: int = 2, rows: int = 50,
                    pause_s: float = 0.5, progress: Callable[[str], None] = lambda s: None) -> dict:
    items = {u["id"]: u for u in load(home)}
    before, errors = len(items), []
    for term in terms:
        for page in range(1, pages + 1):
            try:
                data = fetch(term, page, rows)
            except Exception as e:
                errors.append(f"{term} p{page}: {e.__class__.__name__}")
                break
            batch = data.get("workflows") or []
            for w in batch:
                u = normalize(w)
                if u:
                    items[u["id"]] = u
            progress(f"{term}: page {page}, {len(items)} use-cases so far")
            if len(batch) < rows:
                break
            time.sleep(pause_s)  # be polite to a free public API
    kept = sorted(items.values(), key=lambda u: -u["views"])[:MAX_ITEMS]
    p = store_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"source": "n8n public templates", "fetched_at": time.time(),
                               "items": kept}, indent=0), encoding="utf-8")
    tmp.replace(p)
    return {"total": len(kept), "added": len(kept) - before, "errors": errors}


# ---- matching (local) -----------------------------------------------------------

def your_apps(ctx, profile) -> set[str]:
    """Apps you use, in n8n's vocabulary: profile + desktop apps + web apps seen in Chrome."""
    known = {a for a, _ in APP_MAP.values()}
    out = set()
    names = set(getattr(profile, "apps", []) or []) | {a["app"] for a in ctx.summary.get("apps", [])}
    for n in names:
        n2 = DESKTOP_APPS.get(n, n)
        for app in known:
            if app.lower() == n2.lower() or app.lower() in n2.lower():
                out.add(app)
    for d in (ctx.summary.get("chrome") or {}).get("domains", []):
        for pt in d.get("page_types", {}):
            app = DOMAIN_APPS.get((d["domain"], pt)) or DOMAIN_APPS.get(d["domain"])
            if app:
                out.add(app)
    return out


def match(items: list[dict], apps: set[str], signals: set[str], k: int = TOP_K) -> list[tuple[float, dict]]:
    """Only use-cases built on apps you actually use; evidence and popularity rank them."""
    scored = []
    for u in items:
        overlap = apps & set(u["apps"])
        if not overlap:
            continue
        all_yours = set(u["apps"]) <= apps
        score = 2.0 * len(overlap) + (1.5 if all_yours else 0) + 1.0 * len(signals & set(u["signals"])) \
            + math.log10(u["views"] + 1) / 2
        scored.append((round(score, 2), u))
    scored.sort(key=lambda x: (-x[0], x[1]["id"]))
    # variety: at most 2 examples with the same app set
    out, seen = [], {}
    for sc, u in scored:
        key = tuple(sorted(u["apps"]))
        if seen.get(key, 0) >= 2:
            continue
        seen[key] = seen.get(key, 0) + 1
        out.append((sc, u))
        if len(out) >= k:
            break
    return out


def for_context(ctx, profile, items: list[dict], signals: set[str]) -> list[dict]:
    return [{"ref": f"usecase:{u['id']}", "title": u["title"], "what": u["description"], "apps": u["apps"],
             "uses_ai": u["uses_ai"], "popularity_views": u["views"], "link": u["url"]}
            for _, u in match(items, your_apps(ctx, profile), signals)]
