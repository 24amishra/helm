"""Technique library: the agent's up-to-date knowledge of what's possible.

    seed (shipped, curated)  ┐
                             ├─► library ─► retrieve(signals from evidence, role, apps) ─► top-K in agent context
    refreshes (Claude + web) ┘

* Seed: `techniques_seed.json`, so it works offline and on day one.
* Refresh: `helm techniques refresh` asks Claude (web search) for *current*
  techniques for your role/apps. It sends only role + apps + the titles already in
  the library, previewed and approved like every cloud call. Results are validated,
  deduped and stored in ~/helm/techniques/catalog.json (outside data/: it's
  knowledge, not activity, so Stop & delete everything keeps it).
* Retrieval is deterministic and local: signals are derived from the session's
  evidence (patterns, file-system audit, categories, switching, clicks).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from importlib import resources
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

SIGNALS = (
    "download_then_file", "downloads_clutter", "desktop_screenshots", "leftover_installers",
    "duplicate_files", "pdf_heavy", "copy_between_apps", "startup_routine", "renavigation",
    "repeated_sequence", "high_app_switching", "many_clicks", "email_heavy", "spreadsheet_heavy",
    "browser_research", "coding", "communication", "docs_writing",
)
Signal = Literal[SIGNALS]  # type: ignore[valid-type]
ROLES = ("all", "teacher", "smb", "professional", "student", "creator", "developer")
HELM_ACTIONS = ("move_files_rule", "open_apps", "open_urls", "run_shortcut", "text_replacement", "shell_alias",
                "reminder", "calendar_block", "create_note", "notify", "quit_apps", "open_folder")
TOP_K = 20


class Technique(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9-]{3,80}$")
    title: str = Field(min_length=5, max_length=120)
    summary: str = Field(max_length=400)
    for_roles: list[Literal[ROLES]] = Field(min_length=1)  # type: ignore[valid-type]
    apps: list[str] = Field(default_factory=list, max_length=10)
    categories: list[str] = Field(default_factory=list, max_length=8)
    signals: list[Signal] = Field(min_length=1)
    steps: list[str] = Field(min_length=1, max_length=10)
    tools: list[str] = Field(default_factory=list, max_length=6)
    helm_actions: list[Literal[HELM_ACTIONS]] = Field(default_factory=list)  # type: ignore[valid-type]
    cost: Literal["free", "freemium", "paid"]
    data_leaves_mac: bool
    minutes_saved_per_week: int = Field(ge=0, le=600)
    setup_minutes: int = Field(ge=0, le=600)
    sources: list[str] = Field(default_factory=list, max_length=6)
    origin: Literal["seed", "refresh"]
    added: str


# ---- library -----------------------------------------------------------------

def catalog_path(home: Path) -> Path:
    return home / "techniques" / "catalog.json"


def load_seed() -> list[Technique]:
    raw = json.loads(resources.files("helm").joinpath("techniques_seed.json").read_text(encoding="utf-8"))
    return [Technique.model_validate(t) for t in raw]


def load_library(home: Path) -> list[Technique]:
    """Seed + refreshed techniques; a refreshed entry with the same id wins (newer)."""
    lib = {t.id: t for t in load_seed()}
    p = catalog_path(home)
    if p.exists():
        for t in json.loads(p.read_text(encoding="utf-8")):
            try:
                tech = Technique.model_validate(t)
            except Exception:
                continue  # a bad entry never breaks the library
            lib[tech.id] = tech
    return list(lib.values())


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def merge_refreshed(home: Path, new: list[Technique]) -> list[Technique]:
    """Add validated techniques to the user catalog; skip near-duplicate titles. Atomic write."""
    existing = load_library(home)
    seen_ids = {t.id for t in existing}
    seen_titles = {_norm_title(t.title) for t in existing}
    p = catalog_path(home)
    stored = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    added = []
    for t in new:
        if t.id in seen_ids or _norm_title(t.title) in seen_titles:
            continue
        stored.append(t.model_dump())
        seen_ids.add(t.id)
        seen_titles.add(_norm_title(t.title))
        added.append(t)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(stored, indent=1), encoding="utf-8")
    tmp.replace(p)
    return added


# ---- signals from evidence -----------------------------------------------------

def signals_from_context(ctx) -> set[str]:
    """Deterministic: what the session evidence says this person's work involves."""
    sig: set[str] = set()
    for p in ctx.patterns:
        if p["kind"] in SIGNALS:
            sig.add(p["kind"])
    s = ctx.summary
    fs = s.get("file_system") or {}
    dl, desk = fs.get("Downloads") or {}, fs.get("Desktop") or {}
    if dl.get("files", 0) >= 80 and ((dl.get("age") or {}).get(">90d", 0) >= 30 or dl.get("top_level_files", 0) >= 50):
        sig.add("downloads_clutter")
    if max(desk.get("screenshots", 0), dl.get("screenshots", 0)) >= 10:
        sig.add("desktop_screenshots")
    if dl.get("installers", 0) >= 5:
        sig.add("leftover_installers")
    if any((r or {}).get("duplicate_like", 0) >= 10 for r in fs.values()):
        sig.add("duplicate_files")
    if sum(((r or {}).get("by_type") or {}).get("pdf", 0) for r in fs.values()) >= 50:
        sig.add("pdf_heavy")

    active = max(s.get("session", {}).get("active_minutes", 0), 0.1)
    cats = s.get("categories") or {}
    share = lambda c: cats.get(c, 0) / active
    if cats.get("email", 0) >= 1 or share("email") >= 0.1:
        sig.add("email_heavy")
    if share("spreadsheets") >= 0.15:
        sig.add("spreadsheet_heavy")
    if share("browser") >= 0.35:
        sig.add("browser_research")
    if share("developer-tools") >= 0.25:
        sig.add("coding")
    if share("communication") >= 0.1:
        sig.add("communication")
    if share("documents") >= 0.2:
        sig.add("docs_writing")
    if s.get("app_switches", 0) / active >= 2:
        sig.add("high_app_switching")
    if s.get("total_clicks", 0) / active >= 25:
        sig.add("many_clicks")
    if (s.get("clipboard") or {}).get("copy_then_switch"):
        if sum(x["count"] for x in s["clipboard"]["copy_then_switch"]) >= 3:
            sig.add("copy_between_apps")
    return sig


def roles_from_profile(role_text: str) -> set[str]:
    t = role_text.lower()
    out = {"all"}
    for key, words in {"teacher": ("teacher", "educator", "teach", "professor", "tutor"),
                       "smb": ("business", "owner", "shop", "store", "founder", "freelanc", "bakery",
                               "restaurant", "salon", "contractor", "agency"),
                       "student": ("student",), "developer": ("developer", "engineer", "programmer", "coding"),
                       "creator": ("creator", "designer", "artist", "writer"),
                       "professional": ("professional", "manager", "consultant", "analyst", "real estate",
                                        "accountant", "lawyer", "nurse", "recruiter")}.items():
        if any(w in t for w in words):
            out.add(key)
    return out


def retrieve(library: list[Technique], signals: set[str], roles: set[str], apps: set[str],
             categories: set[str], exclude: set[str] = frozenset(), k: int = TOP_K) -> list[tuple[float, Technique]]:
    """Rank techniques for this person. Evidence (signals) dominates; role/apps refine."""
    apps_l = {a.lower() for a in apps}
    excl = {e.lower() for e in exclude}
    scored = []
    for t in library:
        if any(x.lower() in excl for x in [t.title, *t.tools]):
            continue
        sig = len(signals & set(t.signals))
        role_ok = bool(roles & set(t.for_roles))
        if not role_ok or sig == 0:
            continue  # nothing in the evidence points at it
        score = 3 * sig + (2 if (roles - {"all"}) & set(t.for_roles) else 0) \
            + 1.0 * len(apps_l & {a.lower() for a in t.apps}) + 0.5 * len(categories & set(t.categories)) \
            + min(t.minutes_saved_per_week, 60) / 60
        scored.append((round(score, 2), t))
    scored.sort(key=lambda x: (-x[0], x[1].id))
    return scored[:k]


def for_context(ctx, profile, library: list[Technique], decided_titles: list[str] = ()) -> list[dict]:
    """Retrieve + format the library slice the agent sees (bounded)."""
    sig = signals_from_context(ctx)
    apps = set(profile.apps) | {a["app"] for a in ctx.summary.get("apps", [])}
    cats = set((ctx.summary.get("categories") or {}).keys())
    exclude = set(profile.dont_recommend) | set(decided_titles)
    out = []
    for score, t in retrieve(library, sig, roles_from_profile(profile.role), apps, cats, exclude):
        out.append({"ref": f"technique:{t.id}", "title": t.title, "summary": t.summary,
                    "matches_signals": sorted(sig & set(t.signals)), "tools": t.tools,
                    "helm_can_set_up": bool(t.helm_actions), "cost": t.cost,
                    "data_leaves_mac": t.data_leaves_mac, "steps": t.steps[:4]})
    return out


# ---- refresh (cloud, approved) ------------------------------------------------

REFRESH_SYSTEM = """\
You maintain a library of practical, CURRENT productivity and automation
techniques for everyday computer users on macOS (teachers, small-business owners,
professionals, students, creators, developers). Use web search to find techniques,
features and tools that are new or newly popular (roughly the last 6 months),
especially new capabilities in widely used apps and AI assistants. Each technique
must be real, verifiable (give source URLs you actually found), concrete (named
feature + where to click), and safe (no disabling security, no sharing passwords,
no screen/keystroke recording). Don't repeat titles listed in already_in_library.
Map each technique to the observable signals list (what behavior shows someone
needs it) and to HELM actions only when HELM could genuinely set it up.
Return 5-12 techniques by calling submit_techniques exactly once.
"""


def submit_tool() -> dict:
    props = {
        "id": {"type": "string", "description": "lowercase-kebab-case slug"},
        "title": {"type": "string"}, "summary": {"type": "string"},
        "for_roles": {"type": "array", "items": {"type": "string", "enum": list(ROLES)}},
        "apps": {"type": "array", "items": {"type": "string"}},
        "categories": {"type": "array", "items": {"type": "string"}},
        "signals": {"type": "array", "items": {"type": "string", "enum": list(SIGNALS)}},
        "steps": {"type": "array", "items": {"type": "string"}},
        "tools": {"type": "array", "items": {"type": "string"}},
        "helm_actions": {"type": "array", "items": {"type": "string", "enum": list(HELM_ACTIONS)}},
        "cost": {"type": "string", "enum": ["free", "freemium", "paid"]},
        "data_leaves_mac": {"type": "boolean"},
        "minutes_saved_per_week": {"type": "integer"}, "setup_minutes": {"type": "integer"},
        "sources": {"type": "array", "items": {"type": "string"}},
    }
    return {"name": "submit_techniques", "strict": True, "eager_input_streaming": True,
            "description": "Submit the researched techniques. Call exactly once.",
            "input_schema": {"type": "object", "additionalProperties": False, "required": ["techniques"],
                             "properties": {"techniques": {"type": "array", "items": {
                                 "type": "object", "additionalProperties": False,
                                 "required": list(props), "properties": props}}}}}


def refresh_payload(profile, library: list[Technique]) -> str:
    import yaml
    body = {"focus": {"role": profile.role, "apps": profile.apps},
            "already_in_library": sorted(t.title for t in library)}
    return yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=100)


def payload_hash(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def approval_key(profile) -> str:
    """What you approve: the personal part of the refresh payload (role + apps).
    Library titles are public and change every refresh, so they aren't part of it."""
    return payload_hash(json.dumps({"role": profile.role, "apps": profile.apps}, sort_keys=True))


def validate_refreshed(raw: list[dict], today: Optional[str] = None) -> tuple[list[Technique], int]:
    today = today or time.strftime("%Y-%m-%d")
    good, bad = [], 0
    for r in raw:
        try:
            t = Technique.model_validate({**r, "origin": "refresh", "added": today})
        except Exception:
            bad += 1
            continue
        if not t.sources or not all(u.startswith("https://") for u in t.sources):
            bad += 1  # refreshed techniques must cite where they were found
            continue
        good.append(t)
    return good, bad


def refresh(home: Path, payload: str, call) -> dict:
    """Run an (already approved) refresh. `call(payload) -> (raw list, usage)`."""
    raw, usage = call(payload)
    good, bad = validate_refreshed(raw)
    added = merge_refreshed(home, good)
    log = home / "techniques" / "refresh_log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "payload_hash": payload_hash(payload), "returned": len(raw),
                            "invalid": bad, "added": [t.id for t in added], "usage": usage}) + "\n")
    return {"returned": len(raw), "invalid": bad, "added": added}


def last_refresh(home: Path) -> Optional[dict]:
    log = home / "techniques" / "refresh_log.jsonl"
    if not log.exists():
        return None
    lines = [l for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
    return json.loads(lines[-1]) if lines else None


def call_refresh(payload: str, *, model: str, effort: str, max_searches: int, env_file: Path):
    from .consultant import tool_loop

    def check(inp):
        n = len(inp.get("techniques") or [])
        return None if n >= 3 else "Return at least 3 techniques."
    inp, usage = tool_loop(system=REFRESH_SYSTEM, payload=payload, submit_tool=submit_tool(), model=model,
                           effort=effort, max_searches=max(max_searches, 5), env_file=env_file, check=check)
    return inp["techniques"], usage
