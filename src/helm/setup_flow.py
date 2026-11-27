"""The "Set it up" flow, independent of any UI (the window, CLI and tests drive it).

    confirm ─► building: reading your Mac → designing (Claude) → checking it fits
            ─► inputs (only if needed) ─► preview ─► installing ─► done ─► try it out

The flow emits state dicts through `emit(state)`; the UI renders them. Long steps
run on a worker thread; the UI calls `answer_inputs`, `install`, `try_it`, `cancel`.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import automations as am, builder, consultant, learning, memory, system_profile as sp
from .db import connect
from .profile import ensure_profile, load_profile

STAGES = [("approved", "Approved"), ("system", "Reading your Mac"), ("design", "Designing it for you"),
          ("verify", "Checking it fits your Mac"), ("inputs", "A detail from you"),
          ("preview", "Your preview"), ("install", "Setting it up"), ("done", "Ready")]


class SetupFlow:
    def __init__(self, cfg, rec_id: Optional[int], emit: Callable[[dict], None], *,
                 request_text: Optional[str] = None, design: Optional[Callable] = None,
                 run_async: Callable[[Callable], None] = lambda f: threading.Thread(target=f, daemon=True).start(),
                 live: Callable[[dict], None] = lambda d: None, pace_s: float = 0.12):
        self.cfg, self.rec_id, self.emit = cfg, rec_id, emit
        self.live = live              # fine-grained "what HELM is doing right now" stream for the UI
        self.pace_s = pace_s          # small pause between checks so you can read them
        self._t_design_emit = 0.0
        self.request_text = request_text
        self._design = design            # injectable for tests: (payload, prof) -> Draft
        self._async = run_async
        self.stage_state = {k: "todo" for k, _ in STAGES}
        self.stage_state["approved"] = "done"
        self.draft = self.spec = self.plan = None
        self.prof: dict = {}
        self.payload = ""
        self.title = ""
        self.why = ""
        self.automation_id: Optional[int] = None
        self.error: Optional[str] = None
        self.screen = "confirm"
        self.used_template = False

    # ---- rendering ----------------------------------------------------------------
    def _send(self, **extra) -> None:
        state = {"screen": self.screen, "title": self.title, "why": self.why,
                 "stages": [{"key": k, "label": l, "state": self.stage_state[k]} for k, l in STAGES
                            if k != "inputs" or (self.draft and self.draft.inputs)],
                 "error": self.error, "automation_id": self.automation_id, "used_template": self.used_template}
        state.update(extra)
        self.last_state = state      # so a reopened window can pick up where the setup is
        self.emit(state)

    def _stage(self, key: str, st: str) -> None:
        self.stage_state[key] = st
        self._send()

    def _fail(self, key: str, msg: str, exc: Optional[BaseException] = None, can_retry: bool = True) -> None:
        """Plain-language failure + the technical detail (collapsed in the UI, in the log)."""
        import logging
        from .errors import friendly
        logging.getLogger("helm").warning("setup failed at %s: %s", key, exc or msg)
        self.stage_state[key] = "failed"
        f = friendly(exc, "this automation") if exc is not None else {"title": "Couldn't finish setting this up",
                                                                      "message": msg, "detail": "", "can_retry": can_retry}
        self.error = f["message"]
        self.screen = "error"
        self._send(error_title=f["title"], error_detail=f["detail"], can_retry=f["can_retry"] and can_retry)

    def retry(self) -> None:
        """Start the design again from scratch (Claude designs it fresh)."""
        for k, _ in STAGES:
            self.stage_state[k] = "todo"
        self.stage_state["approved"] = "done"
        self.error, self.draft, self.spec, self.plan, self.used_template = None, None, None, None, False
        self.build()

    # ---- 1. confirm ------------------------------------------------------------------
    def open(self) -> None:
        with connect(self.cfg.db_path) as conn:
            if self.rec_id is not None:
                request, self.evidence, self.pattern_id = builder.request_for_recommendation(conn, self.rec_id)
                d = json.loads(conn.execute("SELECT details FROM recommendations WHERE id=?",
                                            (self.rec_id,)).fetchone()["details"] or "{}")
                self.title = d.get("title", "Your automation")
                self.why = d.get("why_for_you", "")
                from .background import stored_draft
                ready = stored_draft(d)
                if ready is not None and self._design is None:   # designed ahead in the background
                    self.prebuilt = True
                    self._design = lambda payload, prof, _d=ready: _d
            else:
                request, self.evidence, self.pattern_id = {"in_their_words": self.request_text}, None, None
                self.title, self.why = self.request_text or "Your automation", ""
            self.prof = sp.load(self.cfg.home)
            ensure_profile(self.cfg.profile_path)
            person = load_profile(self.cfg.profile_path)
            mems = memory.recall(conn, memory.get_backend(self.cfg), json.dumps(request)[:500])
        self.payload = builder.build_payload(request=request, system=sp.for_builder(self.prof, self.cfg.share_shortcut_names),
                                             evidence=self.evidence, memories=mems, profile=person)
        self.screen = "confirm"
        self._send(payload=self.payload, model=self.cfg.consultant_model, prebuilt=getattr(self, "prebuilt", False))

    # ---- 2. build ----------------------------------------------------------------------
    def build(self) -> None:
        self.screen = "building"
        self._send()
        self._async(self._build_worker)

    def _live(self, kind: str, **data) -> None:
        try:
            self.live({"kind": kind, **data})
        except Exception:
            pass

    def _on_claude(self, kind: str, data: dict) -> None:
        """Relay Claude's stream: reasoning, searches, and the design (code!) as it's written."""
        if kind == "thinking":
            self._live("thinking", text=data["text"])
        elif kind == "text":
            self._live("thinking", text=data["text"])
        elif kind == "search":
            self._live("search", query=data["query"])
        elif kind == "writing":
            self._live("phase", name="writing", text="Claude is writing the automation…")
        elif kind == "tool_input":
            now = time.time()
            if now - self._t_design_emit < 0.1:      # ~10 updates/second is plenty to look live
                return
            self._t_design_emit = now
            self._live("design", **design_view(data["snapshot"]))

    def _build_worker(self) -> None:
        self._stage("system", "active")
        p = self.prof
        self._live("phase", name="system", text="Reading your Mac")
        for line in (f"macOS {p.get('macos')} · {p.get('chip')} · {p.get('ram_gb')} GB memory",
                     f"{p.get('free_disk_gb')} GB free disk",
                     f"{len(p.get('apps', []))} apps installed · default browser {p.get('default_browser')}",
                     "tools: " + ", ".join(k for k, v in (p.get('tools') or {}).items() if v),
                     "HELM permissions: " + ", ".join(f"{k.replace('files_', '')} {'✓' if v else '✕'}"
                                                      for k, v in (p.get('permissions') or {}).items())):
            self._live("check", label=line, ok=True, detail="", group="Your Mac")
            time.sleep(self.pace_s / 2)
        self._stage("system", "done")
        self._stage("design", "active")
        self._live("phase", name="design", text=f"Asking {self.cfg.consultant_model} to design it for your Mac")
        try:
            if self._design:
                self.draft = self._design(self.payload, self.prof)
            else:
                self.draft = builder.build_with_claude(
                    self.payload, self.prof, consultant.tool_loop, model=self.cfg.consultant_model,
                    effort=self.cfg.builder_effort, max_searches=0, env_file=self.cfg.home / ".env",
                    on_event=self._on_claude)
            self._live("design", **design_view({"title": self.draft.raw.get("title"),
                                                "steps": [{"action": st["action"], "params_json": json.dumps(
                                                    {k: v for k, v in st.items() if k != "action"})}
                                                          for st in self.draft.raw.get("steps", [])]}, done=True))
        except Exception as e:
            fallback = None
            if self.rec_id is not None:
                with connect(self.cfg.db_path) as conn:
                    fallback = builder.template_draft(conn, self.rec_id, self.prof)
            if fallback is None:
                return self._fail("design", "", exc=e)
            self.draft, self.used_template = fallback, True
        self.draft.recommendation_id, self.draft.pattern_id = self.rec_id, self.pattern_id
        if self.draft.why:
            self.why = self.draft.why
        self._stage("design", "done")
        if self.draft.inputs:
            self.stage_state["inputs"] = "active"
            self.screen = "inputs"
            self._send(inputs=self.draft.inputs)
            return  # waits for answer_inputs()
        self._finish_design({})

    def answer_inputs(self, answers: dict) -> None:
        self.stage_state["inputs"] = "done"
        self.screen = "building"
        self._send()
        self._async(lambda: self._finish_design(answers))

    def _finish_design(self, answers: dict) -> None:
        self._stage("verify", "active")
        self._live("phase", name="checks", text="Checking it fits your Mac")
        try:
            self.spec = self.draft.finalize({**{i["key"]: i["default"] for i in self.draft.inputs}, **answers})
        except Exception as e:
            return self._fail("verify", "", exc=e)
        for c in am.checks(self.spec, self.prof):            # each check, as it's evaluated
            self._live("check", group="Fits your Mac", **c)
            time.sleep(self.pace_s)
        problems = am.verify(self.spec, self.prof)
        if problems:
            return self._fail("verify", "This design doesn't fit your Mac yet: " + "; ".join(problems)
                              + ". Nothing was installed.")
        self.plan = am.plan(self.spec)
        self.title = self.spec.title
        for w in self.plan.warnings:
            self._live("check", group="Fits your Mac", label="Heads-up", ok=False, detail=w, blocking=False)
        self.dry_runs = self._live_dry_runs()
        self._stage("verify", "done")
        self.stage_state["preview"] = "active"
        self.screen = "preview"
        self._send(**self._preview_state())

    def _live_dry_runs(self) -> list[dict]:
        """Run each script with HELM_DRY_RUN=1 and all writes denied, streaming its output."""
        from . import scripts as SC
        out = []
        for i, st in enumerate(self.spec.steps):
            if st.action != "script":
                continue
            self._live("run_start", step=i, purpose=st.purpose, dry=True, language=st.language,
                       sandbox=SC.describe_sandbox(st.perms.writes, st.perms.network, True))
            try:
                r = SC.run_code(st.language, st.code, writes=st.perms.writes, network=st.perms.network,
                                timeout_s=min(st.timeout_s, 60), cwd=st.cwd, dry_run=True,
                                on_output=lambda line, i=i: self._live("output", step=i, line=line))
                ok, tail = r.ok, r.tail(1500)
            except SC.ScriptError as e:
                ok, tail = False, str(e)
                self._live("output", step=i, line=str(e))
            self._live("run_end", step=i, ok=ok, dry=True)
            out.append({"step": i, "purpose": st.purpose, "ok": ok, "output": tail})
        return out

    def _preview_state(self) -> dict:
        return {"plan": self.plan.lines, "warnings": self.plan.warnings, "system_changes": self.plan.system_changes,
                "trigger": self.spec.trigger.type, "scripts": self.plan.scripts, "dry_runs": getattr(self, "dry_runs", [])}

    # ---- 3. install ------------------------------------------------------------------
    def install(self, allow_system_changes: bool = False) -> None:
        if self.plan.system_changes and not allow_system_changes:
            self.error = "Tick the box to allow the system change(s), or cancel."
            self._send(**self._preview_state())
            return
        self.error = None
        self.stage_state["preview"] = "done"
        self.screen = "building"
        self._stage("install", "active")
        with connect(self.cfg.db_path) as conn:
            try:
                self.automation_id = am.install(conn, self.spec, self.prof, approve_system_changes=allow_system_changes,
                                                recommendation_id=self.rec_id, pattern_id=self.pattern_id,
                                                source="recommendation" if self.rec_id is not None else "prompt")
            except am.InstallError as e:
                return self._fail("install", f"{e}. Nothing was left half-installed.")
        memory.remember_async(self.cfg, f"User installed the automation “{self.spec.title}” "
                              f"({self.spec.trigger.type} trigger, designed by {self.spec.built_by}).", "install")
        if self.spec.trigger.type == "once":
            # a one-time setup: run its steps now, one by one, with you
            self.steps = [{"label": self._step_label(st), "kind": st.action, "state": "todo", "output": ""}
                          for st in self.spec.steps]
            self._t_start = time.time()
            self.screen = "running"
            self._async(lambda: self._run_from(0))
            return
        self._finish_install()

    def _finish_install(self) -> None:
        self.stage_state["install"] = "done"
        self.stage_state["done"] = "done"
        self.screen = "done"
        from . import code_export
        where = code_export.where(self.automation_id, self.spec) if self.automation_id else None
        self._send(summary=self.plan.lines, trigger=self.spec.trigger.type, try_hint=self.try_hint(), where=where,
                   final_checks=getattr(self, "final_checks", []),
                   unchecked=[r["label"] for r in getattr(self, "steps", []) if r.get("state") == "done"
                              and r.get("verified") is None and r.get("kind") in ("manual", "run_in_terminal")])

    # ---- one-time setups: the step runner ---------------------------------------------------
    @staticmethod
    def _step_label(st) -> str:
        return {"script": lambda: f"HELM runs: {st.purpose}", "run_in_terminal": lambda: f"You, in Terminal: {st.purpose}",
                "manual": lambda: f"You do: {st.instruction}", "open_urls": lambda: f"Open {', '.join(st.urls)}",
                "open_apps": lambda: f"Open {', '.join(st.apps)}", "run_shortcut": lambda: f"Run Shortcut “{st.name}”",
                "move_files_rule": lambda: f"Move files from ~/{st.source} to ~/{st.dest}",
                "shell_alias": lambda: f"Add terminal alias {st.name}"}.get(
                    st.action, lambda: am.describe_step(st))()

    def _emit_running(self, **extra) -> None:
        self._send(steps=self.steps, **extra)

    def _run_from(self, i: int) -> None:
        from . import actions as A, scripts as SC
        with connect(self.cfg.db_path) as conn:
            for idx in range(i, len(self.spec.steps)):
                st, row = self.spec.steps[idx], self.steps[idx]
                if row["state"] in ("done", "skipped"):
                    continue
                row["state"] = "running"
                self._emit_running(current=idx)
                try:
                    if st.action == "script":
                        from . import scripts as SC
                        self._live("run_start", step=idx, purpose=st.purpose, dry=False, language=st.language,
                                   sandbox=SC.describe_sandbox(st.perms.writes, st.perms.network, False))
                        res = am.run_script_step(conn, self.automation_id, idx,
                                                 on_output=lambda line, i=idx: self._live("output", step=i, line=line))
                        self._live("run_end", step=idx, ok=res.ok, dry=False,
                                   blocked=[f"{d['op']} {d['path']}" for d in (res.denials or [])])
                        row["output"] = res.tail(1500)
                        from . import troubleshoot as T
                        j = T.judge(st, res, lambda c: am.run_check(c, self.automation_id))
                        if not j.worked:
                            # don't trust "finished": find out what went wrong and propose a fix
                            row["state"] = "trouble"
                            row["reasons"] = j.reasons or ["its output shows errors"]
                            self._emit_running(current=idx, trouble=idx, diagnosing=True)
                            return self._diagnose(idx, st, res, j)
                    elif st.action == "run_in_terminal":
                        SC.open_in_terminal(st.command, st.purpose, am.scripts_dir(self.automation_id))
                        row["state"] = "waiting"
                        row["check"] = st.verify.code if st.verify else ""
                        return self._emit_running(current=idx, waiting=idx,
                                                  has_check=st.verify is not None)
                    elif st.action == "manual":
                        row["state"] = "waiting"
                        row["check"] = st.verify.code if st.verify else ""
                        return self._emit_running(current=idx, waiting=idx, has_check=st.verify is not None)
                    elif st.action == "open_urls":
                        A.open_urls(st)
                    elif st.action == "open_apps":
                        A.open_apps(st)
                    elif st.action == "run_shortcut":
                        A.run_shortcut(st)
                    elif st.action in A.EVERYDAY and st.action != "calendar_block":
                        am.run_everyday_step(conn, self.automation_id, st)
                    # move rules, aliases and calendar blocks were applied by install()
                    row["state"] = "done"
                except Exception as e:
                    row["state"], row["output"] = "failed", str(e)[:1500]
                    return self._emit_running(current=idx, failed=idx)
                self._emit_running(current=idx)
            # all steps done: re-check every step that has a check, so "done" means it's all really there
            self.final_checks = self._final_checks()
            ok_all = all(c["ok"] for c in self.final_checks)
            learning.record_run(conn, self.automation_id, self._t_start, time.time(), trigger="install",
                                outcome="ok" if ok_all else "failed", attended=True)
        self._finish_install()

    def _final_checks(self) -> list[dict]:
        out = []
        for idx, st in enumerate(self.spec.steps):
            check = getattr(st, "verify", None)
            if check is None or self.steps[idx]["state"] != "done":
                continue
            ok, res = am.run_check(check, self.automation_id)
            out.append({"step": idx + 1, "label": self.steps[idx]["label"], "ok": ok, "check": check.code,
                        "output": res[-400:]})
            self._live("check", group="Final check: is it all really there?", label=f"Step {idx + 1}: {self.steps[idx]['label']}",
                       ok=ok, detail=check.code[:120] + ("" if ok else f" → {res.strip()[-160:]}"))
        return out

    # ---- troubleshooting ---------------------------------------------------------------------
    def _diagnose(self, idx: int, st, res, j) -> None:
        from . import troubleshoot as T
        goal = f"{self.spec.title}: {self.spec.description}"
        loop = getattr(self, "trouble_loop", consultant.tool_loop)   # injectable for tests
        kw = {} if loop is not consultant.tool_loop else {
            "model": self.cfg.consultant_model, "effort": "medium", "env_file": self.cfg.home / ".env"}
        d = T.diagnose(st, res, j, goal=goal, system=self.prof, call_loop=loop, **kw)
        self.diagnoses = getattr(self, "diagnoses", {})
        self.diagnoses[idx] = d
        row = self.steps[idx]
        if d.verdict == "worked":          # it did work after all (e.g. "already configured")
            row["state"], row["note"] = "done", d.explanation
            return self._run_from(idx + 1)
        old_writes = set(st.perms.writes)
        new_writes = set((d.fix or {}).get("perms", {}).get("writes", [])) if d.fix else set()
        row["diagnosis"] = {"explanation": d.explanation, "fix_summary": d.fix_summary, "has_fix": d.fix is not None,
                            "adds_writes": sorted(new_writes - old_writes),
                            "adds_network": bool(d.fix and d.fix.get("perms", {}).get("network") and not st.perms.network),
                            "code_changed": bool(d.fix and d.fix.get("code") != st.code),
                            "new_code": (d.fix or {}).get("code") if d.fix and d.fix.get("code") != st.code else None,
                            "alternatives": d.alternatives, "source": d.source,
                            "attempts": getattr(self, "attempts", {}).get(idx, 0)}
        self._emit_running(current=idx, trouble=idx)

    def apply_fix(self, idx: int) -> None:
        """You approved the proposed fix: roll back the failed attempt, swap the step, retry."""
        d = self.diagnoses[idx]
        self.attempts = getattr(self, "attempts", {})
        self.attempts[idx] = self.attempts.get(idx, 0) + 1
        if self.attempts[idx] > 3:
            self.steps[idx]["diagnosis"]["explanation"] = ("HELM has tried 3 fixes for this step. Run it yourself in "
                                                           "Terminal, or skip it.")
            self.steps[idx]["diagnosis"]["has_fix"] = False
            return self._emit_running(current=idx, trouble=idx)
        with connect(self.cfg.db_path) as conn:
            am.rollback_last_attempt(conn, self.automation_id, idx)
            self.spec = am.replace_step(conn, self.automation_id, idx, d.fix)
        if d.lesson:
            memory.remember_async(self.cfg, f"Setup lesson: {d.lesson}", "lesson")
        row = self.steps[idx]
        row.update(state="todo", label=self._step_label(self.spec.steps[idx]))
        row.pop("diagnosis", None)
        self._async(lambda: self._run_from(idx))

    def run_in_terminal_instead(self, idx: int) -> None:
        """Do this step yourself, outside HELM's sandbox, in a Terminal window in front of you."""
        from . import scripts as SC
        st = self.spec.steps[idx]
        with connect(self.cfg.db_path) as conn:
            am.rollback_last_attempt(conn, self.automation_id, idx)
        SC.open_in_terminal(st.code if st.language in ("zsh", "bash") else f"{st.language} <<'HELM'\n{st.code}\nHELM",
                            st.purpose, am.scripts_dir(self.automation_id))
        row = self.steps[idx]
        row["state"], row["kind"] = "waiting", "run_in_terminal"
        row.pop("diagnosis", None)
        self._emit_running(current=idx, waiting=idx, has_check=st.verify is not None)

    def step_done(self, idx: int) -> None:
        """You finished a Terminal / manual step. HELM checks it (if it can), then continues."""
        from . import scripts as SC
        st, row = self.spec.steps[idx], self.steps[idx]
        check = getattr(st, "verify", None)
        if check is not None:
            row["state"] = "checking"
            row["check"] = check.code
            self._emit_running(current=idx)
            ok, out = am.run_check(check, self.automation_id)
            row["output"] = out
            if not ok:   # don't take "I've done it" on faith: show what was checked and what it found
                row["state"] = "waiting"
                row["verified"] = False
                return self._emit_running(current=idx, waiting=idx, has_check=True, check_failed=True)
            row["verified"] = True
        else:
            row["verified"] = None   # nothing a program can observe: on your word (shown as such)
        row["state"] = "done"
        self._async(lambda: self._run_from(idx + 1))

    def step_retry(self, idx: int) -> None:
        self.steps[idx]["state"] = "todo"
        self._async(lambda: self._run_from(idx))

    def step_skip(self, idx: int) -> None:
        self.steps[idx]["state"] = "skipped"
        self._async(lambda: self._run_from(idx + 1))

    def open_terminal_again(self, idx: int) -> None:
        from . import scripts as SC
        st = self.spec.steps[idx]
        SC.open_in_terminal(st.command, st.purpose, am.scripts_dir(self.automation_id))

    # ---- 4. try it out -----------------------------------------------------------------
    def try_hint(self) -> str:
        t = self.spec.trigger.type
        if t == "file_appears":
            rule = next(s for s in self.spec.steps if s.action == "move_files_rule")
            what = (" or ".join(rule.match.extensions) + " file") if rule.match.extensions else "matching file"
            return f"Drop or download a {what} into ~/{rule.source}. HELM will move it to ~/{rule.dest} within seconds."
        return "HELM will run it right now so you can see it work."

    def try_it_label(self) -> str:
        return "Run it again" if self.spec.trigger.type == "once" else "Try it out"

    def try_it(self, open_folders: Callable[[list[Path]], None] = lambda ps: None) -> None:
        aid = self.automation_id
        if self.spec.trigger.type != "file_appears":
            with connect(self.cfg.db_path) as conn:
                rid = am.execute(conn, aid, "manual")
                run = conn.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone() if rid else None
            ok = bool(run and run["outcome"] == "ok")
            self.screen = "tried"
            self._send(tried_ok=ok, tried_text=("It ran." if ok else "It didn't run correctly; check My automations."),
                       saved=learning.fmt_duration(run["saved_seconds"]) if ok else None)
            return
        rule = next(s for s in self.spec.steps if s.action == "move_files_rule")
        from . import actions as A
        open_folders([A.safe_dir(rule.source), A.safe_dir(rule.dest)])
        self.screen = "trying"
        self._send(try_hint=self.try_hint())
        self._async(lambda: self._watch_for_run(aid))

    def _watch_for_run(self, aid: int, timeout_s: float = 300, poll_s: float = 1.0,
                       tick: Optional[Callable[[], None]] = None) -> None:
        """Wait for the runner (or `tick`, in tests) to fire this automation; show the result."""
        with connect(self.cfg.db_path) as conn:
            start_n = conn.execute("SELECT COUNT(*) FROM automation_runs WHERE automation_id=?", (aid,)).fetchone()[0]
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if tick:
                tick()
            with connect(self.cfg.db_path) as conn:
                run = conn.execute("SELECT * FROM automation_runs WHERE automation_id=? ORDER BY id DESC LIMIT 1",
                                   (aid,)).fetchone()
                n = conn.execute("SELECT COUNT(*) FROM automation_runs WHERE automation_id=?", (aid,)).fetchone()[0]
                if n > start_n:
                    moved = [Path(r["dst"]).name for r in conn.execute(
                        "SELECT dst FROM automation_moves WHERE run_id=? AND src != ''", (run["id"],))]
                    self.screen = "tried"
                    self._send(tried_ok=run["outcome"] == "ok",
                               tried_text=(f"Moved {', '.join(moved[:3])}{'…' if len(moved) > 3 else ''} for you."
                                           if moved else "It ran."),
                               saved=learning.fmt_duration(run["saved_seconds"]))
                    return
            time.sleep(poll_s)
        self.screen = "done"
        self._send(summary=self.plan.lines, trigger=self.spec.trigger.type, try_hint=self.try_hint(),
                   note="Didn't see a matching file yet. It keeps running while HELM is open.")

    def undo(self) -> None:
        """One click: reverse everything this automation did."""
        with connect(self.cfg.db_path) as conn:
            r = am.undo_everything(conn, self.automation_id, reason="undone right after setup")
        self.screen = "undone"
        self._send(tried_text=undo_summary(r), problems=r["problems"])


def undo_summary(r: dict) -> str:
    parts = []
    if r["files_restored"] or r["files_removed"]:
        parts.append(f"restored {r['files_restored']} file(s) and removed {r['files_removed']} it created")
    if r["undo_scripts"]:
        parts.append(f"ran {r['undo_scripts']} undo script(s)")
    if r["moves_back"]:
        parts.append(f"moved {r['moves_back']} file(s) back")
    if r.get("items_removed"):
        parts.append(f"deleted {r['items_removed']} reminder(s)/note(s)/event(s) it created")
    head = "Everything it did is undone: " + "; ".join(parts) + "." if parts else "Turned off. It hadn't changed anything yet."
    return head + (" A few things couldn't be undone automatically (see below)." if r["problems"] else "")


def design_view(snapshot: dict, done: bool = False) -> dict:
    """Claude's partial design → what the editor shows: title + each step with its code so far."""
    import jiter
    steps = []
    raw_steps = snapshot.get("steps") or []
    for i, st in enumerate(raw_steps):
        if not isinstance(st, dict):
            continue
        params = {}
        pj = st.get("params_json")
        if isinstance(pj, str) and pj:
            try:
                params = jiter.from_json(pj.encode(), partial_mode="trailing-strings")
            except Exception:
                params = {}
        if not isinstance(params, dict):
            params = {}
        action = st.get("action") or "…"
        code = params.get("code") or params.get("command") or ""
        label = params.get("purpose") or params.get("instruction") or params.get("title") or params.get("folder") \
            or ", ".join(params.get("apps") or params.get("urls") or []) \
            or (f"{params.get('source', '')} → {params.get('dest', '')}" if action == "move_files_rule" else action)
        steps.append({"i": i, "action": action, "label": str(label)[:160], "language": params.get("language", "zsh"),
                      "code": code if isinstance(code, str) else "", "undo": params.get("undo_code") or "",
                      "writing": (not done) and i == len(raw_steps) - 1})
    return {"title": snapshot.get("title") or "", "steps": steps, "done": done}
