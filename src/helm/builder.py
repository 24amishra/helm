"""Builder: Claude custom-designs an automation for THIS user on THIS Mac.

    recommendation (or your own words) + system profile + evidence + memory
        → Claude → AutomationSpec (data, from the vetted action library)
        → validated + verified against this Mac (any problem goes back to Claude once)
        → questions for you (inputs it couldn't know) → plan → your approval → install

Offline / no credits: a few local templates for well-known techniques (`template_draft`).
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml

from . import actions as A
from .automations import AutomationSpec, verify

BUILD_SYSTEM = """\
You are HELM's automation engineer. Design ONE automation, custom-built for this
specific person and this specific Mac. Reason from the evidence (what they actually
do), their system profile (OS, hardware, installed apps, tools, folders, free disk,
permissions), and what HELM remembers about them (preferences, past decisions, what
worked or was reverted). Fit their constraints: use apps and folders that exist,
don't require tools they don't have, respect low disk/RAM, prefer what they already use.

You can only use HELM's action library (HELM executes it; you never write code).
Each step = {action, params_json} where params_json is a JSON object with exactly
these params and types:
{LIBRARY}
Triggers: manual (they click Run), file_appears (needs a move_files_rule), daily {at "HH:MM"},
once (a one-time setup HELM performs right after they approve, step by step with them).

DO THE WORK FOR THEM. Prefer, in order: (1) the vetted actions above; (2) a `script`
HELM runs for them (zsh preferred) for anything else a computer can do (installing a
CLI with brew, `claude mcp add ...`, editing a config file, creating files, calling
an API they're signed in to); (3) `run_in_terminal` ONLY for steps that truly need
the person (browser sign-ins / OAuth approvals, device codes, interactive prompts),
always with a `verify` check (e.g. `gh auth status`, `claude mcp list | grep -q notion`);
(4) `manual` only for what no program can do (e.g. choosing which Notion page).
Steps the person does (manual, run_in_terminal) MUST carry a `verify` check whenever any
program can observe the result (a file/folder exists, a config line is present, `gh auth
status`, `claude mcp list | grep -q notion`, an app is installed): HELM runs it when they
click "I've done it" and won't continue on their word alone.
Use `once` for setups like connecting tools; manual/daily/file_appears for things that repeat.
Everyday routines (most people aren't developers): use reminder, calendar_block (a
repeating focus/routine block), create_note (daily log, meeting template, checklist),
notify (a nudge), quit_apps (focus: close distractions) and open_folder instead of a
script whenever they fit. They need no code, and undo removes what they created.

Script rules (HELM enforces them: macOS sandbox + safety scan; break one and it's rejected):
- Declare minimal perms: every folder it writes (e.g. ~/.claude.json is in home →
  declare "~" subpaths precisely, like ".claude.json" or "Documents/Project"; brew → "/opt/homebrew"
  and "Library/Caches/Homebrew"), network true only if needed (+ network_why), programs used.
- Idempotent (safe to run twice). With HELM_DRY_RUN=1: print what it would do, change nothing.
- No sudo, no curl|sh / downloading and executing code, never read or print secrets,
  keys or tokens, never touch ~/.ssh, Keychains, browser data, or HELM's files.
- undo_code must truly reverse it (brew uninstall, claude mcp remove, remove exactly the
  lines it added). HELM also snapshots files in declared home folders for one-click undo.
- Respect the machine: low disk → HOMEBREW_NO_AUTO_UPDATE is already set; add `brew cleanup`.
- Explain each script in plain English in `purpose`.
- EVERY script needs a `verify` check proving the result is really there (exit 0 = success),
  e.g. `claude mcp list | grep -q notion`, `command -v gh`, `grep -q 'Notion' CLAUDE.md`.
  HELM never trusts "it printed done": a step only counts if the check passes AND the
  sandbox blocked nothing. Don't print success messages the script can't prove.
- Declare the exact files tools write, e.g. the Claude Code CLI saves settings to
  ~/.claude.json (declare ".claude.json") and ~/.claude/ (declare ".claude").


When you need a fact you can't know (e.g. which existing folder they want), put a
placeholder {{key}} in a param and add a needs_input entry with a short question and
a sensible default chosen from their real folders/apps. Estimate
baseline_seconds_per_run honestly: the manual seconds ONE run replaces (per file for
file rules; for a one-time setup, the total manual minutes it replaces in seconds). Limits:
title ≤ 100 chars, description ≤ 500, at most 8 steps, each manual instruction ≤ 1000 chars
(one step each), scripts ≤ 20000 chars. Call submit_automation exactly once.
"""
BUILD_SYSTEM = BUILD_SYSTEM.replace("{LIBRARY}", A.library_reference())

ACTIONS = ["move_files_rule", "open_apps", "open_urls", "run_shortcut", "shell_alias", "manual",
           "script", "run_in_terminal", *A.EVERYDAY]

SUBMIT = {
    "name": "submit_automation", "strict": True, "eager_input_streaming": True,
    "description": "Submit the automation design. Call exactly once.",
    "input_schema": {
        "type": "object", "additionalProperties": False,
        "required": ["title", "description", "trigger_type", "trigger_at", "steps", "needs_input",
                     "baseline_seconds_per_run", "why_it_fits"],
        "properties": {
            "title": {"type": "string"}, "description": {"type": "string"},
            "trigger_type": {"type": "string", "enum": ["manual", "file_appears", "daily", "once"]},
            "trigger_at": {"type": "string", "description": "HH:MM for daily, else empty"},
            "steps": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["action", "params_json"],
                "properties": {"action": {"type": "string", "enum": ACTIONS},
                               "params_json": {"type": "string", "description": "JSON object of this action's params"}}}},
            "needs_input": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["key", "question", "default"],
                "properties": {"key": {"type": "string"}, "question": {"type": "string"}, "default": {"type": "string"}}}},
            "baseline_seconds_per_run": {"type": "integer"},
            "why_it_fits": {"type": "string", "description": "how this design fits their system and habits"},
        },
    },
}


@dataclass
class Draft:
    raw: dict                                   # spec with {{placeholders}}
    inputs: list[dict] = field(default_factory=list)
    why: str = ""
    recommendation_id: Optional[int] = None
    pattern_id: Optional[int] = None
    built_by: str = "claude"

    def finalize(self, answers: dict[str, str]) -> AutomationSpec:
        whole = re.compile(r"^\{\{(\w+)\}\}$")

        def sub(v):
            if isinstance(v, str):
                return re.sub(r"\{\{(\w+)\}\}", lambda m: answers.get(m.group(1), m.group(0)), v)
            if isinstance(v, list):
                out = []
                for x in v:
                    m = whole.match(x) if isinstance(x, str) else None
                    if m and m.group(1) in answers:  # ["{{k}}"] + "a, b" → ["a", "b"]
                        out += [p.strip() for p in answers[m.group(1)].split(",") if p.strip()]
                    else:
                        out.append(sub(x))
                return out
            if isinstance(v, dict):
                return {k: sub(x) for k, x in v.items()}
            return v
        spec = sub(self.raw)
        left = re.findall(r"\{\{(\w+)\}\}", json.dumps(spec))
        if left:
            raise ValueError(f"unanswered inputs: {', '.join(sorted(set(left)))}")
        return AutomationSpec.model_validate(spec)


MANUAL_MAX = 1000
MAX_STEPS = 8


def _split_text(text: str, limit: int) -> list[str]:
    """Split at sentence boundaries into chunks ≤ limit (hard-wrap only if a sentence is huge)."""
    import re as _re
    parts, cur = [], ""
    for sent in _re.split(r"(?<=[.!?])\s+", text.strip()):
        while len(sent) > limit:
            parts.append(sent[:limit].rstrip()); sent = sent[limit:].lstrip()
        if cur and len(cur) + 1 + len(sent) > limit:
            parts.append(cur); cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur)
    return parts


def repair(raw: dict) -> dict:
    """Fix harmless, mechanical issues in a design instead of rejecting it: over-long
    manual steps are split (nothing lost), over-long titles/descriptions trimmed.
    Never touches what an action DOES (sources, destinations, matches, URLs, apps)."""
    steps = []
    for st in raw.get("steps", []):
        if st.get("action") == "manual" and isinstance(st.get("instruction"), str) and len(st["instruction"]) > MANUAL_MAX:
            steps += [{"action": "manual", "instruction": chunk} for chunk in _split_text(st["instruction"], MANUAL_MAX)]
        else:
            steps.append(st)
    # too many steps: merge consecutive manual steps (still within the per-step limit)
    while len(steps) > MAX_STEPS:
        for i in range(len(steps) - 1):
            a, b = steps[i], steps[i + 1]
            if a.get("action") == b.get("action") == "manual" and len(a["instruction"]) + len(b["instruction"]) + 1 <= MANUAL_MAX:
                steps[i:i + 2] = [{"action": "manual", "instruction": f"{a['instruction']} {b['instruction']}"}]
                break
        else:
            break  # can't merge safely: let validation report it
    out = dict(raw, steps=steps)
    if isinstance(out.get("title"), str) and len(out["title"]) > 100:
        out["title"] = out["title"][:97].rstrip() + "…"
    if isinstance(out.get("description"), str) and len(out["description"]) > 500:
        out["description"] = out["description"][:497].rstrip() + "…"
    return out


def _raw_from_tool(inp: dict) -> dict:
    steps = []
    for s in inp["steps"]:
        params = json.loads(s["params_json"] or "{}")
        if not isinstance(params, dict):
            raise ValueError("params_json must be a JSON object")
        params.pop("action", None)
        steps.append({"action": s["action"], **params})
    trig = {"type": inp["trigger_type"]}
    if inp["trigger_type"] == "daily":
        trig["at"] = inp["trigger_at"]
    return repair({"title": inp["title"], "description": inp["description"], "trigger": trig, "steps": steps,
                   "baseline_seconds_per_run": max(0, min(int(inp["baseline_seconds_per_run"]), 3600)),
                   "built_by": "claude"})


def _short_errors(e: Exception) -> str:
    """Pydantic errors as compact 'where: what' pairs (useful to Claude, no input dumps)."""
    from pydantic import ValidationError
    if isinstance(e, ValidationError):
        return "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:8])
    return str(e)[:300]


def check_draft(inp: dict, prof: dict) -> Optional[str]:
    """Validate Claude's design with default answers filled in; any problem goes back to Claude."""
    try:
        d = Draft(_raw_from_tool(inp), inp.get("needs_input") or [])
        spec = d.finalize({i["key"]: i["default"] for i in d.inputs})
    except Exception as e:
        return f"The design is invalid: {_short_errors(e)}. Fix exactly these points; keep everything else."
    problems = verify(spec, prof)
    if problems:
        return "The design doesn't fit this Mac: " + "; ".join(problems) + ". Redesign within their system."
    from .automations import plan
    warns = plan(spec).warnings
    if warns:
        return ("The rule would move files that look like they belong in other existing folders: "
                + "; ".join(warns) + ". Narrow the match (e.g. name_contains) so only the intended files move.")
    return None


def build_payload(*, request: dict, system: dict, evidence: Optional[dict], memories: list[str],
                  profile) -> str:
    body = {"what_to_build": request, "person": {"role": profile.role, "apps": profile.apps,
                                                 "constraints": profile.constraints},
            "system_profile": system}
    if evidence:
        body["evidence"] = evidence
    if memories:
        body["what_helm_remembers"] = memories
    return yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=100)


def build_with_claude(payload: str, prof: dict, call_loop: Callable, **kw) -> Draft:
    """`call_loop` = consultant.tool_loop (injected for tests)."""
    from .consultant import tool_loop  # noqa: F401  (documented default)
    kw.setdefault("max_fixes", 2)  # designs get two correction rounds
    inp, _usage = call_loop(system=BUILD_SYSTEM, payload=payload, submit_tool=SUBMIT,
                            check=lambda i: check_draft(i, prof), **kw)
    d = Draft(_raw_from_tool(inp), inp.get("needs_input") or [], why=inp.get("why_it_fits", ""))
    return d


def request_for_recommendation(conn: sqlite3.Connection, rec_id: int) -> tuple[dict, Optional[dict], Optional[int]]:
    """What to build + the evidence behind it (abstract), from a recommendation."""
    r = conn.execute("SELECT * FROM recommendations WHERE id=?", (rec_id,)).fetchone()
    if r is None:
        raise KeyError(f"no recommendation {rec_id}")
    d = json.loads(r["details"] or "{}")
    request = {k: d.get(k) for k in ("title", "build_goal", "what_it_is", "why_for_you", "setup_steps", "technique")
               if d.get(k)}
    evidence, pattern_id = {}, None
    for ref in d.get("evidence_refs", []):
        if ref.startswith("pattern:"):
            pattern_id = int(ref.split(":")[1])
            p = conn.execute("SELECT kind, description, tokens FROM patterns WHERE id=?", (pattern_id,)).fetchone()
            if p:
                evidence[ref] = {"kind": p["kind"], "what": p["description"], "steps": json.loads(p["tokens"])}
        elif ref.startswith("fs:") and d.get("session_id"):
            a = conn.execute("SELECT summary FROM session_analyses WHERE session_id=?", (d["session_id"],)).fetchone()
            if a:
                evidence[ref] = (json.loads(a["summary"]).get("file_system") or {}).get(ref[3:])
    return request, (evidence or None), pattern_id


# ---- offline floor: a few templates ------------------------------------------------------

def template_draft(conn: sqlite3.Connection, rec_id: int, prof: dict) -> Optional[Draft]:
    request, evidence, pattern_id = request_for_recommendation(conn, rec_id)
    row = conn.execute("SELECT details FROM recommendations WHERE id=?", (rec_id,)).fetchone()
    opp = json.loads(row["details"] or "{}").get("opportunity") if row else None
    if opp:
        from .opportunities import template as opp_template
        raw = opp_template(opp)
        if raw:
            return Draft(raw, [], recommendation_id=rec_id, pattern_id=pattern_id, built_by="template")
    tech = (request.get("technique") or request.get("title") or "").lower()
    folders = prof.get("folders") or {}
    docs = folders.get("Documents") or []
    ext = None
    for v in (evidence or {}).values():
        if isinstance(v, dict) and v.get("steps"):
            m = re.search(r"file:moved:Downloads>[^:]*:(\.\w+)", " ".join(v["steps"]))
            ext = ext or (m.group(1) if m else None)

    def draft(raw, inputs):
        return Draft(raw | {"built_by": "template"}, inputs, recommendation_id=rec_id, pattern_id=pattern_id,
                     built_by="template")

    if "auto-file" in tech or "file your downloads" in tech:
        e = ext or ".pdf"
        default = next((f"Documents/{d}" for d in docs if e.strip(".").lower() in d.lower()), f"Documents/{e.strip('.').upper()}s")
        return draft({"title": f"Auto-file {e} downloads", "trigger": {"type": "file_appears"},
                      "steps": [{"action": "move_files_rule", "source": "Downloads", "dest": "{{dest}}",
                                 "match": {"extensions": [e]}, "existing": False}],
                      "baseline_seconds_per_run": 20},
                     [{"key": "dest", "question": f"Which folder should new {e} downloads go to?", "default": default}])
    if "screenshot" in tech:
        return draft({"title": "Screenshots into their own folder", "trigger": {"type": "file_appears"},
                      "steps": [{"action": "move_files_rule", "source": "Desktop", "dest": "{{dest}}",
                                 "match": {"screenshots_only": True}, "existing": True}],
                      "baseline_seconds_per_run": 10},
                     [{"key": "dest", "question": "Where should screenshots go?", "default": "Pictures/Screenshots"}])
    if "installer" in tech:
        return draft({"title": "Park leftover installers", "trigger": {"type": "file_appears"},
                      "steps": [{"action": "move_files_rule", "source": "Downloads", "dest": "Downloads/Installers",
                                 "match": {"extensions": [".dmg", ".pkg"]}, "existing": True}],
                      "baseline_seconds_per_run": 5}, [])
    if "downloads" in tech and ("clear" in tech or "archive" in tech or "backlog" in tech):
        return draft({"title": "Archive old downloads", "trigger": {"type": "daily", "at": "09:00"},
                      "steps": [{"action": "move_files_rule", "source": "Downloads", "dest": "{{dest}}",
                                 "match": {"older_than_days": 90}, "existing": True}],
                      "baseline_seconds_per_run": 5},
                     [{"key": "dest", "question": "Where should downloads older than 90 days go?",
                       "default": "Documents/Archive"}])
    return None
