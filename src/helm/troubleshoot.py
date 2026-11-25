"""When a setup step doesn't really work: notice, diagnose, propose a fix.

A step "worked" only if it exited 0, the sandbox blocked nothing, and its verify
check passes. Otherwise (or when output looks like an error despite exit 0):

  1. deterministic: sandbox denials name the exact path. If that path may be
     safely allowed, propose the same step with that permission added.
  2. Claude (troubleshooter): goal + code + output + denials + verify result +
     system profile → plain-English diagnosis and, if possible, a revised step,
     validated exactly like any design (schema, safety scan, permissions).

Nothing is applied without your OK; a failed attempt's file changes are rolled
back before a retry. Lessons are remembered so future designs get it right.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import actions as A, scripts as SC


@dataclass
class Judgment:
    worked: bool
    reasons: list[str] = field(default_factory=list)       # why HELM isn't convinced
    uncertain: bool = False                                  # exit 0, no denials, but error-ish output & no verify
    verify_output: str = ""


@dataclass
class Diagnosis:
    verdict: str                     # failed | worked | unclear
    explanation: str                 # plain English, for the person
    cause: str                       # sandbox_permission | missing_tool | network | sign_in | wrong_command | other
    fix: Optional[dict] = None       # revised step (dict, validated)
    fix_summary: str = ""            # e.g. "Allow writing ~/.claude.json (and its temp files)"
    alternatives: list[str] = field(default_factory=list)   # "terminal", "skip", "manual"
    lesson: str = ""                 # what to remember for next time
    source: str = "helm"             # helm (deterministic) | claude


def judge(step: A.Script, result: "SC.RunResult", run_check: Callable[[A.Check], tuple[bool, str]]) -> Judgment:
    reasons = []
    if result.timed_out:
        reasons.append(f"it took longer than {step.timeout_s}s and was stopped")
    elif result.exit_code != 0:
        reasons.append(f"it exited with an error (code {result.exit_code})")
    if result.denials:
        reasons.append("HELM's sandbox blocked: " + "; ".join(f"{d['op']} {d['path']}" for d in result.denials[:4]))
    vout = ""
    if step.verify is not None and not reasons:
        ok, vout = run_check(step.verify)
        if not ok:
            reasons.append("its check says it didn't take effect")
    sus = result.suspicious() if not reasons else []
    uncertain = bool(sus) and step.verify is None
    return Judgment(worked=not reasons and not uncertain, reasons=reasons, uncertain=uncertain, verify_output=vout)


def _denied_dirs_or_files(denials: list[dict]) -> list[str]:
    """Denied write paths → what to declare (the file itself; its siblings are covered by prefix)."""
    out = []
    for d in denials:
        if not d["op"].startswith("file-write"):
            continue
        p = d["path"]
        # temp files next to a target (".claude.json.tmp.123") → declare the target prefix
        base = Path(p)
        for marker in (".tmp", ".lock", ".bak", "~"):
            if marker in base.name:
                base = base.with_name(base.name.split(marker)[0])
                break
        out.append(str(base))
    return list(dict.fromkeys(out))


def deterministic(step: A.Script, result: "SC.RunResult") -> Optional[Diagnosis]:
    """Sandbox blocked a write → propose allowing exactly that path (if it's allowed at all)."""
    targets = _denied_dirs_or_files(result.denials or [])
    if not targets:
        net = [d for d in (result.denials or []) if d["op"].startswith("network")]
        if net and not step.perms.network:
            fixed = step.model_copy(update={"perms": step.perms.model_copy(update={
                "network": True, "network_why": step.perms.network_why or "it needs to reach the internet"})})
            return Diagnosis("failed", "The step needed the internet, but it wasn't allowed to connect.",
                             "sandbox_permission", fixed.model_dump(), "Allow this step to use the internet",
                             ["terminal", "skip"], f"“{step.purpose}” needs network access.")
        return None
    home = str(SC._home())
    allowed, refused = [], []
    for t in targets:
        rel = t.replace(home + "/", "", 1) if t.startswith(home + "/") else t
        try:
            SC.resolve_write_path(rel)
            allowed.append(rel)
        except SC.ScriptError as e:
            refused.append(f"{t} ({e})")
    pretty = lambda p: ("~/" + p) if not p.startswith("/") else p
    if refused and not allowed:
        return Diagnosis("failed", "The step tried to change something HELM never lets scripts touch: "
                         + "; ".join(refused) + ". You can run this step yourself in Terminal instead.",
                         "sandbox_permission", None, "", ["terminal", "skip"])
    new_writes = list(dict.fromkeys(step.perms.writes + allowed))
    fixed = step.model_copy(update={"perms": step.perms.model_copy(update={"writes": new_writes})})
    names = ", ".join(pretty(a) for a in allowed)
    return Diagnosis(
        "failed",
        f"It didn't actually work: HELM's sandbox stopped it from saving {names}, so the change wasn't "
        f"kept even though the step said it finished.",
        "sandbox_permission", fixed.model_dump(),
        f"Allow this step to write {names} (and the temporary files saved next to it)",
        ["terminal", "skip"],
        f"Steps that run `{', '.join(step.perms.programs) or step.language}` need write access to {names}.")


# ---- Claude as troubleshooter --------------------------------------------------------------

TROUBLE_SYSTEM = """\
You are HELM's troubleshooter. A setup step HELM ran for a person didn't clearly work.
Decide what happened from the evidence (goal, code, exit code, output, sandbox
denials, verify check, their system), explain it in one or two plain sentences for a
non-technical person, and propose the smallest fix:
- revise_script: a corrected step (same action library rules: declared minimal
  permissions, idempotent, HELM_DRY_RUN support, undo_code, a `verify` check, no sudo,
  no curl|sh, no secrets). Only if a script can really fix it.
- terminal: the person should run it themselves in Terminal (e.g. needs sign-in or
  admin rights or touches something HELM's sandbox protects).
- skip: it's optional or already done.
If the output shows it actually worked (e.g. "already exists"), say verdict "worked".
Also write a short `lesson` HELM should remember for future designs.
Call submit_diagnosis exactly once.
"""

SUBMIT = {
    "name": "submit_diagnosis", "strict": True,
    "description": "Your diagnosis and proposed fix. Call exactly once.",
    "input_schema": {"type": "object", "additionalProperties": False,
                     "required": ["verdict", "explanation", "cause", "fix_kind", "revised_step_json", "fix_summary", "lesson"],
                     "properties": {
                         "verdict": {"type": "string", "enum": ["failed", "worked", "unclear"]},
                         "explanation": {"type": "string"},
                         "cause": {"type": "string", "enum": ["sandbox_permission", "missing_tool", "network",
                                                              "sign_in", "wrong_command", "other"]},
                         "fix_kind": {"type": "string", "enum": ["revise_script", "terminal", "skip", "none"]},
                         "revised_step_json": {"type": "string", "description": "for revise_script: the full corrected "
                                               "script step as JSON (action 'script'); else empty"},
                         "fix_summary": {"type": "string", "description": "one line: what the fix changes"},
                         "lesson": {"type": "string"}}},
}


def validate_revision(raw_json: str) -> tuple[Optional[dict], Optional[str]]:
    try:
        d = json.loads(raw_json)
        d["action"] = "script"
        st = A.Script.model_validate(d)
    except Exception as e:
        return None, f"revised_step_json is invalid: {str(e)[:300]}"
    blocks = SC.lint(st.code)[0] + SC.lint(st.undo_code)[0]
    if blocks:
        return None, "the revised script is blocked by HELM's safety scan: " + "; ".join(blocks)
    for w in st.perms.writes:
        try:
            SC.resolve_write_path(w)
        except SC.ScriptError as e:
            return None, f"revised permission not allowed: {e}"
    return st.model_dump(), None


def with_claude(step: A.Script, result: "SC.RunResult", judgment: Judgment, goal: str, system: dict,
                call_loop: Callable, **kw) -> Diagnosis:
    import yaml
    payload = yaml.safe_dump({
        "goal_of_the_whole_setup": goal, "this_step": step.model_dump(),
        "result": {"exit_code": result.exit_code, "timed_out": result.timed_out, "output_tail": result.tail(3000),
                   "sandbox_denials": result.denials, "verify_check_output": judgment.verify_output,
                   "why_helm_is_not_convinced": judgment.reasons or ["output contains error-looking lines"],
                   "error_looking_lines": result.suspicious()},
        "system": {k: system.get(k) for k in ("macos", "free_disk_gb", "tools", "shell", "default_browser")},
    }, sort_keys=False, allow_unicode=True, width=100)

    def check(inp):
        if inp.get("fix_kind") == "revise_script":
            _, problem = validate_revision(inp.get("revised_step_json") or "")
            return problem
        return None

    kw.setdefault("max_fixes", 2)
    inp, _ = call_loop(system=TROUBLE_SYSTEM, payload=payload, submit_tool=SUBMIT, check=check, max_searches=0, **kw)
    fix = validate_revision(inp["revised_step_json"])[0] if inp["fix_kind"] == "revise_script" else None
    alts = {"terminal": ["terminal", "skip"], "skip": ["skip", "terminal"]}.get(inp["fix_kind"], ["terminal", "skip"])
    return Diagnosis(inp["verdict"], inp["explanation"], inp["cause"], fix, inp["fix_summary"], alts,
                     inp.get("lesson", ""), source="claude")


def diagnose(step: A.Script, result: "SC.RunResult", judgment: Judgment, *, goal: str, system: dict,
             call_loop: Optional[Callable] = None, **kw) -> Diagnosis:
    d = deterministic(step, result)
    if d is not None:
        return d
    if call_loop is None:
        return Diagnosis("failed" if judgment.reasons else "unclear",
                         "This step didn't clearly work: " + ("; ".join(judgment.reasons) or "its output shows errors")
                         + ".", "other", None, "", ["terminal", "skip"])
    try:
        return with_claude(step, result, judgment, goal, system, call_loop, **kw)
    except Exception as e:
        from .errors import friendly
        f = friendly(e)
        return Diagnosis("failed" if judgment.reasons else "unclear",
                         "This step didn't clearly work, and HELM couldn't ask Claude why "
                         f"({f['title'].lower()}). " + "; ".join(judgment.reasons), "other", None, "",
                         ["terminal", "skip"])
