"""`helm` command line. Shares all state with the menu-bar app through the DB."""
from __future__ import annotations

import argparse
import sys

import json
import subprocess
import textwrap
import time

from . import consultant, maintenance, privacy, state
from .profile import ensure_profile, load_profile
from .config import load_config
from .db import connect, read_state


def _fmt_status(conn) -> str:
    st = read_state(conn)
    if st.state == "off":
        return "off"
    left = state.session_remaining(conn) or 0
    mins = f"{int(left // 60)}m{int(left % 60):02d}s of active time left"
    if st.state == "watching":
        return f"watching (session {st.session_id}, {mins})"
    why = {"user": "you paused", "hotkey": "paused by hotkey",
           "never_watch": f"auto-paused: {st.blocked_by}",
           "interrupted": "Helm was closed mid-session; run `helm session` (or Resume in the menu) to continue"}[st.pause_reason]
    return f"paused: {why} (session {st.session_id}, {mins})"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="helm", description="Helm: local-first workflow scout.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show watching / paused / off")
    s = sub.add_parser("start", help="start a watching session (capture arrives in Phase 2)")
    s.add_argument("--minutes", type=int, default=None)
    sub.add_parser("pause", help="pause capture")
    sub.add_parser("resume", help="resume capture")
    sub.add_parser("stop", help="end the current session")
    sub.add_parser("prune", help="delete raw events older than retention_hours now")
    pg = sub.add_parser("purge", help="STOP & DELETE EVERYTHING in ~/helm/data")
    pg.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    sub.add_parser("menubar", help="run the menu-bar app")

    nw = sub.add_parser("never-watch", help="manage the never-watch list")
    nws = nw.add_subparsers(dest="nw_cmd", required=True)
    nws.add_parser("list")
    for verb in ("add", "remove"):
        a = nws.add_parser(verb)
        a.add_argument("kind", choices=["app", "domain", "keyword"])
        a.add_argument("value")

    se = sub.add_parser("session", help="watch for N minutes in this terminal (Ctrl-C stops)")
    se.add_argument("--minutes", type=int, default=None)
    se.add_argument("--quick", action="store_true",
                    help="short test cycle (test_session_minutes, default 2 active minutes)")
    sh = sub.add_parser("show", help="debug view: exactly what a session captured")
    sh.add_argument("session", nargs="?", type=int, help="session id (default: latest)")
    sh.add_argument("--summary-only", action="store_true")
    sub.add_parser("permissions", help="which macOS permissions Helm has right now")
    tq = sub.add_parser("techniques", help="the agent's technique library")
    tq.add_argument("action", nargs="?", choices=["list", "refresh", "show", "match"], default="list")
    tq.add_argument("arg", nargs="?", help="technique id (show) or session id (match)")
    tq.add_argument("--yes", action="store_true")
    uc = sub.add_parser("usecases", help="real-world automation examples from n8n's public library")
    uc.add_argument("action", nargs="?", choices=["list", "import", "match"], default="list")
    uc.add_argument("arg", nargs="?", help="session id (match) or app filter (list)")
    uc.add_argument("--yes", action="store_true")
    sy = sub.add_parser("system", help="what HELM knows about this Mac (for tailoring automations)")
    sy.add_argument("--refresh", action="store_true")
    st = sub.add_parser("setup", help="set up a recommendation: HELM builds an automation tailored to your Mac")
    st.add_argument("rec_id", type=int)
    st.add_argument("--offline", action="store_true", help="use a local template instead of Claude")
    st.add_argument("--yes", action="store_true", help="accept defaults and confirmations (testing)")
    bd = sub.add_parser("build", help="describe an automation in your own words; Claude designs it for your Mac")
    bd.add_argument("request", nargs="+")
    bd.add_argument("--yes", action="store_true")
    sub.add_parser("rules", help="run automation rules in this terminal (the HELM app does this when open)")
    me = sub.add_parser("memory", help="what HELM remembers about you (mem0, on this Mac)")
    me.add_argument("action", nargs="?", choices=["list", "search", "forget"], default="list")
    me.add_argument("query", nargs="*")
    sub.add_parser("saved", help="running total of time your automations saved")
    au = sub.add_parser("automations", help="my automations: status, runs, time saved")
    au.add_argument("action", nargs="?", choices=["list", "reenable", "run", "off", "undo-moves"], default="list")
    au.add_argument("id", nargs="?", type=int)
    pt = sub.add_parser("patterns", help="repeated patterns Helm has found (local)")
    pt.add_argument("--session", type=int, default=None, help="(re)analyze this session first")
    pt.add_argument("--all", action="store_true", help="include automated/dismissed")
    sub.add_parser("profile", help="edit your work profile (what consultant mode sends)")
    c = sub.add_parser("consult", help="get current workflow/AI recommendations from the cloud consultant")
    c.add_argument("--dry-run", action="store_true", help="show exactly what would be sent, send nothing")
    c.add_argument("--yes", action="store_true", help="skip the send confirmation")
    c.add_argument("--session", nargs="?", const="last", default=None,
                   help="include a session's summary (default: latest); at least one rec will be based on it")
    r = sub.add_parser("recs", help="list recommendations; approve or deny them")
    r.add_argument("action", nargs="?", choices=["list", "all", "show", "approve", "deny"], default="list")
    r.add_argument("id", nargs="?", type=int)
    r.add_argument("--note", default=None)
    r.add_argument("--not-useful", action="store_true", help="with deny: mark as not useful (for scout report)")

    args = p.parse_args(argv)
    cfg = load_config()

    if args.cmd == "menubar":
        from .menubar import run  # imports AppKit; keep CLI fast otherwise
        run()
        return 0

    if args.cmd == "purge":
        if not args.yes:
            ans = input(f"Stop Helm and permanently delete everything in {cfg.data_dir}?\n"
                        f"Automations are turned off; files they already moved stay where they are "
                        f"(undo them first with `helm automations undo-moves ID` if you want them back). [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                print("cancelled")
                return 1
        removed = maintenance.purge_everything(cfg)
        print(f"stopped; deleted {cfg.data_dir} ({len(removed)} files). "
              f"Kept config.yaml and never_watch.yaml.")
        return 0

    if args.cmd == "never-watch":
        nwl = privacy.NeverWatch.load(cfg.never_watch_path)
        if args.nw_cmd == "list":
            print(f"# your additions: {cfg.never_watch_path}")
            for kind in ("apps", "domains", "keywords"):
                defaults = getattr(privacy, f"DEFAULT_{kind.upper()}")
                print(f"{kind}:")
                for v in sorted(getattr(nwl, kind)):
                    print(f"  {v}{'  (built-in)' if v in defaults else ''}")
            return 0
        kind = args.kind + "s"
        if args.nw_cmd == "add":
            privacy.add_entry(cfg.never_watch_path, kind, args.value)
            print(f"added {args.value!r} to never-watch {kind}")
        else:
            if args.value.lower() in getattr(privacy, f"DEFAULT_{kind.upper()}"):
                print("that's a built-in default; it can only be changed in src/helm/privacy.py")
                return 1
            ok = privacy.remove_entry(cfg.never_watch_path, kind, args.value)
            print("removed" if ok else "not found")
        return 0

    if args.cmd == "profile":
        if ensure_profile(cfg.profile_path):
            print(f"created {cfg.profile_path} from a draft; review it before consulting")
        subprocess.run(["open", "-t", str(cfg.profile_path)])
        return 0

    if args.cmd == "consult":
        return _consult(cfg, dry_run=args.dry_run, yes=args.yes, session=args.session)

    if args.cmd == "session":
        minutes = cfg.test_session_minutes if args.quick else (args.minutes or cfg.session_minutes)
        return _session(cfg, minutes)

    if args.cmd == "show":
        return _show(cfg, args.session, args.summary_only)

    if args.cmd == "permissions":
        return _permissions(cfg)

    if args.cmd == "usecases":
        return _usecases(cfg, args)

    if args.cmd == "techniques":
        return _techniques(cfg, args)

    if args.cmd == "memory":
        from . import memory
        b = memory.get_backend(cfg)
        if args.action == "forget":
            if input("Forget everything HELM has learned about you? [y/N] ").strip().lower() not in ("y", "yes"):
                return 1
            b.wipe()
            print("forgotten")
            return 0
        items = b.search(" ".join(args.query), 10) if args.action == "search" else b.all()
        print(f"backend: {cfg.memory_backend}")
        for i in items:
            print(f"  • {i}")
        with connect(cfg.db_path) as conn:
            facts = memory.facts(conn)
        if args.action == "list" and facts:
            print("facts from your history:")
            for f in facts:
                print(f"  · {f}")
        return 0

    if args.cmd == "system":
        return _system(cfg, args.refresh)
    if args.cmd in ("setup", "build"):
        return _setup(cfg, args)
    if args.cmd == "rules":
        return _rules(cfg)

    if args.cmd in ("saved", "automations"):
        return _automations(cfg, args)

    if args.cmd == "patterns":
        return _patterns(cfg, args.session, args.all)

    if args.cmd == "recs":
        return _recs(cfg, args)

    with connect(cfg.db_path) as conn:
        try:
            if args.cmd == "start":
                state.start(conn, args.minutes or cfg.session_minutes)
            elif args.cmd == "pause":
                state.pause(conn, "user")
            elif args.cmd == "resume":
                cur = read_state(conn)
                if cur.state == "paused" and cur.pause_reason == "interrupted":
                    from .capture import CaptureLock
                    probe = CaptureLock()
                    if probe.acquire():  # nobody is capturing: resuming would be a lie
                        probe.release()
                        print("helm: nothing is capturing; run `helm session` (or Resume in the menu) "
                              "to continue this session", file=sys.stderr)
                        return 1
                state.resume(conn)
            elif args.cmd == "stop":
                state.stop(conn)
            elif args.cmd == "prune":
                n = maintenance.prune(conn, cfg.retention_hours)
                print(f"deleted {n} raw events older than {cfg.retention_hours}h")
        except state.TransitionError as e:
            print(f"helm: {e}", file=sys.stderr)
            return 1
        print(_fmt_status(conn))
    return 0


def _session(cfg, minutes: int) -> int:
    from AppKit import NSDate, NSRunLoop

    from .capture import CaptureLock, FolderThread, FolderWatcher, mac_sampler
    from pathlib import Path
    lock = CaptureLock()
    if not lock.acquire():
        print("helm: the menu-bar app is already capturing; use it, or quit it first", file=sys.stderr)
        return 1
    sampler = mac_sampler(cfg.db_path, privacy.NeverWatch.load(cfg.never_watch_path))
    with connect(cfg.db_path) as conn:
        state.interrupt_if_orphaned(conn)
        cur = read_state(conn)
        if cur.state == "paused" and cur.pause_reason == "interrupted":
            st = state.resume(conn)
            left = state.session_remaining(conn) or 0
            print(f"Resuming session {st.session_id}: {left / 60:.1f} active minutes to go.")
        else:
            try:
                st = state.start(conn, minutes)
            except state.TransitionError as e:
                lock.release()
                print(f"helm: {e}", file=sys.stderr)
                return 1
            from . import fs_audit
            fs_audit.run_in_background(cfg.db_path, st.session_id)
            print(f"Watching for {minutes} active minutes (session {st.session_id}). Work normally; "
                  f"breaks are fine (idle time doesn't count). Ctrl-C pauses; run again to resume.")
        maintenance.prune(conn, cfg.retention_hours)
    sid = st.session_id
    import signal

    def _interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, _interrupt)   # also when started in the background
    signal.signal(signal.SIGTERM, _interrupt)  # kill/logout: pause (resumable), never leave "watching"
    folders = FolderThread(cfg.db_path, FolderWatcher(Path.home())).start()
    outcome = "completed"
    try:
        while True:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(1.0))
            sampler.tick()
            with connect(cfg.db_path) as conn:
                cur = read_state(conn)
                if cur.state == "off" or cur.session_id != sid:
                    outcome = None  # stopped elsewhere
                    break
                left = state.session_remaining(conn) or 0
                if left <= 0:
                    break
                if state.session_expired(conn):
                    outcome = "expired"
                    break
            print(f"\r  {_fmt_status_short(cur, left)} · {sampler.stats['stored']} events  ", end="", flush=True)
    except KeyboardInterrupt:
        outcome = "interrupted"
    finally:
        folders.stop()
        sampler.save_diagnostics()
        with connect(cfg.db_path) as conn:
            if outcome == "interrupted":
                if read_state(conn).state != "off":
                    state.pause(conn, "interrupted")
            elif outcome:
                state.stop(conn, reason=outcome)
        lock.release()
    if outcome == "interrupted":
        print(f"\nPaused session {sid}; your active minutes are kept. Run `helm session` to continue.")
        return 0
    with connect(cfg.db_path) as conn:
        n = analyze_and_save(conn, sid)
    print(f"\nSession {sid} ended; {n} pattern(s) found (`helm patterns`). See what was captured: "
          f"`helm show {sid}` · get recommendations: `helm consult --session {sid}`")
    return 0


def _fmt_status_short(st, left: float) -> str:
    mm = f"{int(left // 60)}:{int(left % 60):02d} active left"
    if st.state == "watching":
        return f"◉ watching, {mm}"
    return f"‖ paused ({st.blocked_by or st.pause_reason}), {mm}"


def analyze_and_save(conn, sid: int, notices: list | None = None, share_folder_names: bool | None = None) -> int:
    """Session end: mine patterns, then score/revert/evolve automations."""
    from . import learning
    from .patterns import analyze_session, save_patterns
    from .summary import summarize
    from . import agent_context, local_recs
    found = analyze_session(conn, sid)
    n = save_patterns(conn, sid, found, summarize(conn, sid)["session"]["active_minutes"])
    pids = [r[0] for r in conn.execute("SELECT pattern_id FROM pattern_sightings WHERE session_id=?", (sid,))]
    if share_folder_names is None:
        from .config import load_config
        share_folder_names = load_config().share_folder_names
    agent_context.snapshot_session(conn, sid, pids, share_folder_names=share_folder_names)  # survives the 24h prune
    from . import techniques
    from .config import load_config, helm_home
    from .profile import load_profile
    cfg_home = helm_home()
    try:
        prof = load_profile(cfg_home / "profile.yaml") if (cfg_home / "profile.yaml").exists() else None
    except Exception:
        prof = None
    local_recs.generate(conn, agent_context.build(conn, sid),  # ≥1 specific rec, even offline
                        library=techniques.load_library(cfg_home), profile=prof)
    try:   # things HELM can set up from what's on this Mac (e.g. connect Notion to Claude Code)
        from pathlib import Path as _P
        from . import opportunities, system_profile
        opportunities.generate(conn, sid, opportunities.signals(
            conn, system_profile.load(cfg_home), list(prof.apps) if prof else [], _P.home()))
    except Exception as e:   # never let an optional finder break session analysis
        print(f"  (opportunity finder skipped: {e})")
    from .automations import HelmExecutor
    msgs = learning.after_session(conn, sid, HelmExecutor(conn))
    if notices is not None:
        notices.extend(msgs)
    for m in msgs:
        print(f"  ↺ {m}")
    if msgs:
        from . import memory
        from .config import load_config as _lc
        for m in msgs:
            memory.remember_async(_lc(), f"HELM learning loop: {m}", "learning")
    return n


def _usecases(cfg, args) -> int:
    from . import agent_context, techniques as tq, usecases as uc
    items = uc.load(cfg.home)
    if args.action == "import":
        print("HELM will search n8n's public template library (api.n8n.io) for these app names only:\n  "
              + ", ".join(uc.SEARCH_APPS) + "\nNothing about you or your activity is sent. "
              "Only titles, short descriptions, app lists and view counts are stored (no workflows).")
        if not args.yes and input("Import? [y/N] ").strip().lower() not in ("y", "yes"):
            print("cancelled")
            return 1
        res = uc.import_usecases(cfg.home, progress=lambda m: print(f"\r  {m:<60}", end="", flush=True))
        print(f"\n{res['total']} use-cases stored ({res['added']:+d})."
              + (f" {len(res['errors'])} request(s) failed: {', '.join(res['errors'][:3])}" if res["errors"] else ""))
        return 0 if res["total"] else 1
    if not items:
        print("No use-cases yet: run `helm usecases import`.")
        return 0
    if args.action == "list":
        sel = [u for u in items if not args.arg or args.arg.lower() in " ".join(u["apps"]).lower()]
        print(f"{len(items)} use-cases from n8n{f'; {len(sel)} with {args.arg!r}' if args.arg else ''} (top by views):")
        for u in sel[:25]:
            print(f"  {u['id']:<10} {u['title'][:80]}  [{', '.join(u['apps'])}]{' · AI' if u['uses_ai'] else ''}")
        return 0
    ensure_profile(cfg.profile_path)
    prof = load_profile(cfg.profile_path)
    with connect(cfg.db_path) as conn:
        try:
            row = _resolve_session(conn, args.arg)
        except KeyError as e:
            print(f"helm: {e}", file=sys.stderr)
            return 1
        ctx = agent_context.build(conn, row["id"])
    apps = uc.your_apps(ctx, prof)
    print(f"Apps of yours n8n knows: {', '.join(sorted(apps)) or '(none yet)'}")
    for ex in uc.for_context(ctx, prof, items, tq.signals_from_context(ctx)):
        print(f"  {ex['ref']:<18} {ex['title'][:80]}  [{', '.join(ex['apps'])}]")
    return 0


def _techniques(cfg, args) -> int:
    from . import agent_context, techniques as tq
    lib = tq.load_library(cfg.home)
    if args.action == "list":
        last = tq.last_refresh(cfg.home)
        print(f"{len(lib)} techniques ({sum(t.origin == 'seed' for t in lib)} curated, "
              f"{sum(t.origin == 'refresh' for t in lib)} from refreshes; last refresh: "
              f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(last['ts'])) if last else 'never'})")
        for t in sorted(lib, key=lambda t: (t.origin, t.id)):
            print(f"  {t.id:<28} {t.title}  [{', '.join(t.signals)}]{'  · HELM can set up' if t.helm_actions else ''}")
        return 0
    if args.action == "show":
        t = next((t for t in lib if t.id == args.arg), None)
        if t is None:
            print("helm: no such technique", file=sys.stderr)
            return 1
        print(consultant.yaml_dump(t.model_dump()).rstrip())
        return 0
    if args.action == "match":
        ensure_profile(cfg.profile_path)
        prof = load_profile(cfg.profile_path)
        with connect(cfg.db_path) as conn:
            try:
                row = _resolve_session(conn, args.arg)
            except KeyError as e:
                print(f"helm: {e}", file=sys.stderr)
                return 1
            ctx = agent_context.build(conn, row["id"])
        sig = tq.signals_from_context(ctx)
        print(f"Session {row['id']} signals: {', '.join(sorted(sig)) or '(none)'}\nRole tags: "
              f"{', '.join(sorted(tq.roles_from_profile(prof.role)))}\nTop techniques for you:")
        for item in tq.for_context(ctx, prof, lib):
            print(f"  {item['ref']:<40} {item['title']}  (matches {', '.join(item['matches_signals'])})")
        return 0
    # refresh
    if ensure_profile(cfg.profile_path):
        print(f"Created a draft profile at {cfg.profile_path}; review it first.")
        return 1
    prof = load_profile(cfg.profile_path)
    payload = tq.refresh_payload(prof, lib)
    print(f"── This exact text will be sent to {cfg.consultant_model} (Anthropic API) ──\n{payload.rstrip()}\n"
          f"── plus the fixed research instructions in src/helm/techniques.py. Nothing about your activity. ──")
    if not args.yes and input("Send it? [y/N] ").strip().lower() not in ("y", "yes"):
        print("not sent")
        return 1
    approve_path = cfg.home / "techniques" / "approved_payload"
    approve_path.parent.mkdir(parents=True, exist_ok=True)
    approve_path.write_text(tq.approval_key(prof))  # auto-refresh may resend while role+apps are unchanged
    print("Researching current techniques (1–3 minutes)…")
    try:
        res = tq.refresh(cfg.home, payload, lambda pl: tq.call_refresh(
            pl, model=cfg.consultant_model, effort=cfg.consultant_effort,
            max_searches=cfg.consultant_max_searches, env_file=cfg.home / ".env"))
    except consultant.ConsultError as e:
        print(f"helm: refresh failed: {e}", file=sys.stderr)
        return 1
    print(f"Added {len(res['added'])} new technique(s) ({res['returned']} returned, {res['invalid']} rejected "
          f"as invalid/unsourced, the rest already known):")
    for t in res["added"]:
        print(f"  + {t.title}  ({', '.join(t.sources[:1])})")
    return 0


def _system(cfg, refresh: bool) -> int:
    from . import system_profile as sp
    prof = sp.load(cfg.home, refresh=refresh)
    view = sp.for_builder(prof, cfg.share_shortcut_names)
    print(consultant.yaml_dump(view).rstrip())
    return 0


def _ask(question: str, default: str, yes: bool) -> str:
    if yes:
        return default
    ans = input(f"{question} [{default}] ").strip()
    return ans or default


def _confirm(prompt: str, yes: bool) -> bool:
    return yes or input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def _setup(cfg, args) -> int:
    """Recommendation or your own words → tailored spec → questions → plan → approve → install."""
    from . import automations as am, builder, memory, system_profile as sp
    prof = sp.load(cfg.home)
    ensure_profile(cfg.profile_path)
    person = load_profile(cfg.profile_path)
    yes = getattr(args, "yes", False)
    with connect(cfg.db_path) as conn:
        if args.cmd == "setup":
            try:
                request, evidence, pattern_id = builder.request_for_recommendation(conn, args.rec_id)
            except KeyError as e:
                print(f"helm: {e}", file=sys.stderr)
                return 1
            rec_id = args.rec_id
        else:
            request, evidence, pattern_id, rec_id = {"in_their_words": " ".join(args.request)}, None, None, None
        draft = None
        if args.cmd == "setup" and args.offline:
            draft = builder.template_draft(conn, rec_id, prof)
            if draft is None:
                print("helm: no offline template for this one; run without --offline to have Claude design it")
                return 1
        else:
            mem = memory.recall(conn, memory.get_backend(cfg), json.dumps(request)[:500])
            payload = builder.build_payload(request=request, system=sp.for_builder(prof, cfg.share_shortcut_names),
                                            evidence=evidence, memories=mem, profile=person)
            print(f"── This exact text will be sent to {cfg.consultant_model} to design your automation ──\n"
                  f"{payload.rstrip()}\n── plus HELM's fixed builder instructions (src/helm/builder.py) ──")
            if not _confirm("Send it?", yes):
                print("not sent")
                return 1
            print("Designing an automation for your Mac…")
            try:
                draft = builder.build_with_claude(
                    payload, prof, consultant.tool_loop, model=cfg.consultant_model, effort=cfg.builder_effort,
                    max_searches=0, env_file=cfg.home / ".env")
            except consultant.ConsultError as e:
                fallback = builder.template_draft(conn, rec_id, prof) if rec_id else None
                if fallback is None:
                    from .errors import one_line
                    print(f"helm: {one_line(e, 'this automation')}", file=sys.stderr)
                    return 1
                print(f"(Claude unavailable: {e}. Using HELM's offline template.)")
                draft = fallback
            draft.recommendation_id, draft.pattern_id = rec_id, pattern_id
        if draft.why:
            print(f"\nWhy this fits you: {draft.why}")
        answers = {i["key"]: _ask(i["question"], i["default"], yes) for i in draft.inputs}
        try:
            spec = draft.finalize(answers)
        except Exception as e:
            print(f"helm: the design isn't valid: {e}", file=sys.stderr)
            return 1
        problems = am.verify(spec, prof)
        if problems:
            print("helm: this doesn't fit your Mac:\n  - " + "\n  - ".join(problems), file=sys.stderr)
            return 1
        pl = am.plan(spec)
        print(f"\n“{spec.title}”: here's exactly what HELM will do:\n{pl.text()}")
        if not _confirm("Set it up?", yes):
            print("not installed")
            return 1
        sys_ok = True
        if pl.system_changes:
            sys_ok = _confirm("Allow the system change(s) marked ! above?", yes)
            if not sys_ok:
                print("not installed (system change declined)")
                return 1
        try:
            aid = am.install(conn, spec, prof, approve_system_changes=sys_ok, recommendation_id=rec_id,
                             pattern_id=pattern_id, source="prompt" if rec_id is None else "recommendation")
        except am.InstallError as e:
            print(f"helm: {e}", file=sys.stderr)
            return 1
        memory.remember(memory.get_backend(cfg), f"User installed automation “{spec.title}” "
                        f"({spec.trigger.type}); designed by {spec.built_by}.", "install")
    print(f"Installed as automation #{aid}. "
          f"{'It runs while HELM is open. ' if spec.trigger.type != 'manual' else 'Run it from the menu or `helm automations run ' + str(aid) + '`. '}"
          f"Turn off anytime: `helm automations off {aid}`.")
    return 0


def _rules(cfg) -> int:
    from . import automations as am
    r = am.Runner(cfg.db_path)
    print("Running automation rules here (Ctrl-C to stop). The HELM app does this automatically when open.")
    try:
        while True:
            n = r.tick()
            if n:
                print(f"  {time.strftime('%H:%M:%S')} ran {n} automation(s)")
            time.sleep(r.every_s)
    except KeyboardInterrupt:
        return 0


def _automations(cfg, args) -> int:
    from . import learning
    week = time.time() - 7 * 86400
    with connect(cfg.db_path) as conn:
        total, wk = learning.time_saved(conn), learning.time_saved(conn, since=week)
        print(f"⏱ Helm has saved you {learning.fmt_duration(total)} in total · "
              f"{learning.fmt_duration(wk)} this week (net: slower runs count against it)")
        if args.cmd == "saved":
            return 0
        from . import automations as am
        if args.action != "list" and args.id is None:
            print("helm: give an automation id", file=sys.stderr)
            return 1
        if args.action == "reenable":
            try:
                learning.reenable(conn, args.id, am.HelmExecutor(conn))
            except ValueError as e:
                print(f"helm: {e}", file=sys.stderr)
                return 1
            print(f"re-enabled #{args.id}")
            return 0
        if args.action == "run":
            rid = am.execute(conn, args.id, "manual")
            print("ran" if rid else "not run (is it active?)")
            return 0 if rid else 1
        if args.action == "off":
            am.turn_off(conn, args.id)
            from . import memory
            t = conn.execute("SELECT title FROM automations WHERE id=?", (args.id,)).fetchone()[0]
            memory.remember_async(cfg, f"User turned off the automation “{t}” themselves.", "turn_off").join(timeout=60)
            print(f"turned off #{args.id} (files it already moved stay put; `helm automations undo-moves {args.id}` moves them back)")
            return 0
        if args.action == "undo-moves":
            back, skipped = am.undo_moves(conn, args.id)
            print(f"moved {back} file(s) back" + (f"; {skipped} skipped (gone, or their old spot is taken)" if skipped else ""))
            return 0
        rows = conn.execute("SELECT * FROM automations ORDER BY status='active' DESC, id").fetchall()
        if not rows:
            print("No automations yet: they arrive in Phase 4/5 (build → review → launch).")
        for a in rows:
            runs = conn.execute("SELECT COUNT(*), COALESCE(SUM(saved_seconds),0) FROM automation_runs "
                                "WHERE automation_id=?", (a["id"],)).fetchone()
            print(f"[{a['id']:>3}] {a['title'] or a['template_id']} v{a['version']}  ({a['status']})  "
                  f"{runs[0]} runs · saved {learning.fmt_duration(runs[1])}"
                  + (f"\n      {a['status_reason']}" if a["status_reason"] else ""))
        for p in conn.execute("SELECT * FROM automation_proposals WHERE status='pending'"):
            print(f"  💡 proposal for #{p['automation_id']}: {p['description']}")
    return 0


def _patterns(cfg, session_id, include_all: bool) -> int:
    from .patterns import list_patterns
    with connect(cfg.db_path) as conn:
        if session_id is not None:
            print(f"session {session_id}: {analyze_and_save(conn, session_id)} pattern(s)")
        rows = list_patterns(conn, include_all)
        if not rows:
            print("no patterns yet: they appear after sessions where you repeat something 3+ times")
            return 0
        for r in rows:
            print(f"[{r['id']:>3}] {r['kind']:<20} ~{r['est_minutes_per_week'] or 0:.0f} min/wk (est.) · "
                  f"seen {r['total_occurrences']}x in {r['sessions']} session(s) · {r['status']}\n"
                  f"      {r['description']}")
    return 0


def _resolve_session(conn, ref):
    from .summary import session_row
    row = session_row(conn, None if ref in (None, "last") else int(ref))
    if row is None:
        raise KeyError("no sessions yet: run `helm session` or start one from the menu bar")
    return row


def _show(cfg, session_id, summary_only: bool) -> int:
    from .summary import summarize, timeline
    with connect(cfg.db_path) as conn:
        try:
            row = _resolve_session(conn, session_id)
        except KeyError as e:
            print(f"helm: {e}", file=sys.stderr)
            return 1
        sid = row["id"]
        if not summary_only:
            lines = timeline(conn, sid)
            print(f"── Session {sid}: {len(lines)} raw events (local only; deleted after "
                  f"{cfg.retention_hours:g}h) ──")
            print("\n".join(lines) or "  (none: pruned, or nothing captured)")
        print(f"\n── Summary (this is what `helm consult --session {sid}` would send) ──")
        print(consultant.yaml_dump(summarize(conn, sid)).rstrip())
    return 0


def _permissions(cfg) -> int:
    from . import macos
    from .capture import FolderWatcher
    from pathlib import Path
    ax = macos.accessibility_trusted()
    print(f"Accessibility (window titles): {'granted' if ax else 'NOT granted: titles skipped'}")
    fw = FolderWatcher(Path.home())
    fw.poll()
    for name in fw.roots:
        print(f"Files & Folders → {name}: {'NOT granted' if name in fw.unreadable else 'readable'}")
    probe = macos.ChromeProbe()
    print("Automation → Chrome: checked when Chrome is in front during a session "
          f"{'(last error: ' + probe.last_error + ')' if probe.last_error else ''}")
    print("Not needed: Screen Recording, Input Monitoring, Full Disk Access. See docs/permissions.md")
    return 0


def _consult(cfg, dry_run: bool, yes: bool, session=None) -> int:
    if ensure_profile(cfg.profile_path):
        print(f"Created a draft profile at {cfg.profile_path}.\n"
              f"Review it (`helm profile`), then run `helm consult` again.")
        return 1
    profile = load_profile(cfg.profile_path)
    sid, ctx = None, None
    with connect(cfg.db_path) as conn:
        if session is not None:
            try:
                row = _resolve_session(conn, session)
            except KeyError as e:
                print(f"helm: {e}", file=sys.stderr)
                return 1
            if row["ended_at"] is None:
                print("helm: that session is still running", file=sys.stderr)
                return 1
            sid = row["id"]
            from . import agent_context
            ctx = agent_context.build(conn, sid)
            if not ctx.summary["apps"]:
                print(f"helm: session {sid} has no captured activity", file=sys.stderr)
                return 1
        from . import memory
        mems = memory.recall(conn, memory.get_backend(cfg),
                             f"{profile.role} {' '.join(profile.apps)} preferences, rejected and approved recommendations")
        payload, ref_set = consultant.prepare(conn, profile, ctx, cfg.home, memories=mems)
    print(f"── This exact text will be sent to {cfg.consultant_model} (Anthropic API) ──")
    print(payload.rstrip())
    print("── plus Helm's fixed instructions (src/helm/consultant.py). Nothing Helm observed is sent. ──")
    if dry_run:
        return 0
    if not yes and input("Send it? [y/N] ").strip().lower() not in ("y", "yes"):
        print("not sent")
        return 1
    print("Researching current tools and workflows (usually 1–3 minutes)…")
    call = lambda pl: consultant.call_claude(
        pl, model=cfg.consultant_model, effort=cfg.consultant_effort,
        max_searches=cfg.consultant_max_searches, env_file=cfg.home / ".env",
        require_observed=sid is not None, ref_set=ref_set)
    with connect(cfg.db_path) as conn:
        try:
            ids = consultant.run_consult(conn, payload, cfg.consultant_model, call, session_id=sid,
                                         ref_set=ref_set)
        except consultant.ConsultError as e:
            from .errors import one_line
            print(f"helm: {one_line(e, 'recommendations')}", file=sys.stderr)
            return 1
    print(f"{len(ids)} new recommendations. Review with `helm recs`.\n")
    return _recs(cfg, argparse.Namespace(action="list", id=None, note=None, not_useful=False))


def _recs(cfg, args) -> int:
    with connect(cfg.db_path) as conn:
        if args.action in ("list", "all"):
            where = "" if args.action == "all" else "WHERE status IN ('pending','shown','snoozed')"
            rows = conn.execute(f"SELECT * FROM recommendations {where} ORDER BY score DESC").fetchall()
            if not rows:
                print("no recommendations" + ("" if args.action == "all" else " waiting for a decision"))
                return 0
            for r in rows:
                d = json.loads(r["details"] or "{}")
                title = d.get("title", r["play_id"] or f"detection {r['detection_id']}")
                meta = (f"~{d['minutes_saved_per_week']} min/wk · {d['setup_minutes']} min setup · {d['cost']}"
                        f"{' · sends data to cloud' if d.get('data_leaves_mac') else ''}") if d else ""
                seen = " · 👁 from your session" if d.get("based_on") == "observed_session" else ""
                print(f"[{r['id']:>3}] {title}  ({r['status']}){seen}\n      {meta}")
            print("\n`helm recs show ID` for details · `helm recs approve ID` / `helm recs deny ID [--not-useful]`")
            return 0
        if args.id is None:
            print("helm: give a recommendation ID", file=sys.stderr)
            return 1
        if args.action == "show":
            r = conn.execute("SELECT * FROM recommendations WHERE id=?", (args.id,)).fetchone()
            if r is None:
                print("not found", file=sys.stderr)
                return 1
            if r["status"] == "pending":
                conn.execute("UPDATE recommendations SET status='shown', shown_at=? WHERE id=?",
                             (time.time(), args.id))
            d = json.loads(r["details"] or "{}")
            w = lambda t: textwrap.fill(t, 88, initial_indent="  ", subsequent_indent="  ")
            print(f"{d['title']}  [{d['category']}]  ({r['status']})\n")
            print("What it is:\n" + w(d["what_it_is"]) + "\n\nWhy for you:\n" + w(d["why_for_you"]) + "\n")
            if d.get("based_on") == "observed_session":
                print(f"Based on what Helm saw in session {d.get('session_id')}:\n" + w(d.get("evidence", "")) + "\n")
            print("Setup (Helm shows these steps; it never runs them):")
            for i, step in enumerate(d["setup_steps"], 1):
                print(textwrap.fill(step, 88, initial_indent=f"  {i}. ", subsequent_indent="     "))
            print(f"\n~{d['minutes_saved_per_week']} min/week saved · {d['setup_minutes']} min setup · "
                  f"{d['cost']} · confidence {d['confidence']:.0%} · "
                  f"{'sends your data to a cloud service' if d['data_leaves_mac'] else 'stays on your Mac'}")
            if d.get("sources"):
                print("Sources:\n" + "\n".join(f"  {u}" for u in d["sources"]))
            return 0
        decision = "approved" if args.action == "approve" else "denied"
        try:
            consultant.decide(conn, args.id, decision, note=args.note, not_useful=args.not_useful)
        except (KeyError, ValueError) as e:
            print(f"helm: {e}", file=sys.stderr)
            return 1
        from . import memory
        memory.remember_async(cfg, memory.decision_text(conn, args.id, decision, args.note, args.not_useful),
                              "decision").join(timeout=60)
        print(f"{'approved' if args.action == 'approve' else 'denied'} #{args.id}" + (" (noted as not useful)" if args.not_useful else ""))
        return 0


if __name__ == "__main__":
    sys.exit(main())
