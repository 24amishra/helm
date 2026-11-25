"""Phase D/E: actions, specs, verify, plan, install, runner, undo, builder, memory facts."""
import json
import os
import time

import pytest

from helm import actions as A, automations as am, builder, learning, memory
from helm.automations import AutomationSpec


@pytest.fixture
def fhome(tmp_path, monkeypatch):
    h = tmp_path / "files"
    for d in ("Downloads", "Desktop", "Documents/School"):
        (h / d).mkdir(parents=True)
    monkeypatch.setenv("HELM_FILES_HOME", str(h))
    return h


PROF = {"apps": ["Google Chrome", "Visual Studio Code", "Notes"], "tools": {"shortcuts": True},
        "shortcuts": ["Start my day"], "shell": "zsh", "free_disk_gb": 20,
        "permissions": {"files_downloads": True, "files_desktop": True, "files_documents": True},
        "folders": {"Documents": ["School"], "Downloads": [], "Desktop": []}}


def old_file(p, age=10):
    p.write_text("x")
    t = time.time() - age
    os.utime(p, (t, t))
    return p


def pdf_rule(existing=False, trigger="file_appears"):
    return AutomationSpec.model_validate({
        "title": "File PDFs", "trigger": {"type": trigger},
        "steps": [{"action": "move_files_rule", "source": "Downloads", "dest": "Documents/School",
                   "match": {"extensions": ["pdf"]}, "existing": existing}],
        "baseline_seconds_per_run": 20})


# ---- actions -----------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["../etc", "/etc", "~/x", "Library/Preferences", ".ssh", "Documents/../../x",
                                 "Documents/.hidden", "Applications/Safari.app"])
def test_safe_dir_refuses(fhome, bad):
    with pytest.raises(A.ActionError):
        A.safe_dir(bad)


def test_symlink_escape_refused(fhome, tmp_path):
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", fhome / "Documents" / "link")
    with pytest.raises(A.ActionError):
        A.safe_dir("Documents/link")


def test_moves_never_overwrite_and_undo(fhome):
    (fhome / "Documents/School/a.pdf").write_text("existing")
    old_file(fhome / "Downloads/a.pdf")
    old_file(fhome / "Downloads/b.txt")
    rule = pdf_rule().steps[0]
    log = A.move_files(rule, A.candidates(rule))
    assert (fhome / "Documents/School/a.pdf").read_text() == "existing"      # untouched
    assert (fhome / "Documents/School/a (2).pdf").exists()
    assert (fhome / "Downloads/b.txt").exists()                              # didn't match
    assert A.undo_moves(log) == (1, 0) and (fhome / "Downloads/a.pdf").exists()


def test_rules_skip_partial_and_fresh_files(fhome):
    old_file(fhome / "Downloads/x.pdf.crdownload")
    (fhome / "Downloads/fresh.pdf").write_text("still downloading")
    assert A.candidates(pdf_rule().steps[0]) == []


def test_runtime_action_validation():
    with pytest.raises(Exception):
        A.OpenUrls(urls=["http://insecure.example"])
    with pytest.raises(Exception):
        A.OpenApps(apps=["Safari; rm -rf ~"])
    with pytest.raises(Exception):
        A.ShellAlias(name="gs", command="echo 'x'")


def test_alias_file_and_zshrc_line(fhome):
    (fhome / ".zshrc").write_text("export X=1\n")
    A.add_source_line(); A.add_source_line()
    assert (fhome / ".zshrc").read_text().count("added by HELM") == 1
    A.add_alias(A.ShellAlias(name="gs", command="git status"))
    with pytest.raises(A.ActionError):
        A.add_alias(A.ShellAlias(name="gs", command="git status"))
    A.remove_alias("gs"); A.remove_source_line()
    assert (fhome / ".zshrc").read_text() == "export X=1\n"
    assert "gs" not in (fhome / ".helm_aliases.zsh").read_text()


# ---- spec, verify, plan ----------------------------------------------------------------

def test_spec_coherence():
    with pytest.raises(Exception):
        AutomationSpec.model_validate({"title": "x x", "trigger": {"type": "file_appears"},
                                       "steps": [{"action": "open_apps", "apps": ["Notes"]}]})
    with pytest.raises(Exception):
        AutomationSpec.model_validate({"title": "x x", "trigger": {"type": "daily", "at": "09:00"},
                                       "steps": [{"action": "manual", "instruction": "do it"}]})
    with pytest.raises(Exception):
        AutomationSpec.model_validate({"title": "x x", "trigger": {"type": "daily"},
                                       "steps": [{"action": "open_apps", "apps": ["Notes"]}]})
    with pytest.raises(Exception):  # unknown action = not in the library
        AutomationSpec.model_validate({"title": "x x", "trigger": {"type": "manual"},
                                       "steps": [{"action": "run_python", "code": "import os"}]})


def test_verify_against_this_mac(fhome):
    spec = AutomationSpec.model_validate({"title": "Start", "trigger": {"type": "manual"}, "steps": [
        {"action": "open_apps", "apps": ["Notes", "Photoshop"]},
        {"action": "run_shortcut", "name": "Nope"},
        {"action": "move_files_rule", "source": "Nowhere", "dest": "Documents/X"}]})
    probs = " | ".join(am.verify(spec, PROF))
    assert "Photoshop" in probs and "Nope" in probs and "Nowhere" in probs
    no_access = dict(PROF, permissions={"files_downloads": False})
    assert any("access" in p for p in am.verify(pdf_rule(), no_access))
    assert am.verify(pdf_rule(), PROF) == []


def test_plan_shows_files_and_system_changes(fhome):
    old_file(fhome / "Downloads/a.pdf")
    p = am.plan(pdf_rule(existing=True))
    assert p.files_now == 1 and "a.pdf" in p.text()
    alias = AutomationSpec.model_validate({"title": "Alias", "trigger": {"type": "manual"},
                                           "steps": [{"action": "shell_alias", "name": "gs", "command": "git status"}]})
    assert am.plan(alias).system_changes


# ---- install / run / undo ----------------------------------------------------------------

def test_install_runner_learning_and_undo(conn, fhome):
    old_file(fhome / "Downloads/backlog.pdf")
    conn.execute("INSERT INTO recommendations (source, play_id, text, score, created_at, details) "
                 "VALUES ('consultant','x','t',1,0,'{\"title\": \"File PDFs\"}')")
    aid = am.install(conn, pdf_rule(existing=True), PROF, approve_system_changes=False, recommendation_id=1, now=100)
    assert (fhome / "Documents/School/backlog.pdf").exists()
    assert conn.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0] == 0     # tidy-up isn't "saved time"
    assert conn.execute("SELECT status FROM recommendations").fetchone()[0] == "approved"

    r = am.Runner(None)
    r.db_path = None
    old_file(fhome / "Downloads/new1.pdf"); old_file(fhome / "Downloads/new2.pdf")
    rid = am.execute(conn, aid, "file")
    run = conn.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone()
    assert run["baseline_seconds"] == 40 and run["saved_seconds"] > 35                 # 2 files × 20s
    assert am.execute(conn, aid, "file") is None                                       # nothing new: no run
    assert learning.time_saved(conn) > 35

    back, skipped = am.undo_moves(conn, aid)
    assert back == 3 and (fhome / "Downloads/backlog.pdf").exists()


def test_failing_automation_auto_reverts(conn, fhome):
    spec = AutomationSpec.model_validate({"title": "Start my day", "trigger": {"type": "manual"},
                                          "steps": [{"action": "run_shortcut", "name": "Start my day"}]})
    aid = am.install(conn, spec, PROF, approve_system_changes=False)
    import helm.actions as acts
    orig = acts.run_shortcut
    acts.run_shortcut = lambda s: (_ for _ in ()).throw(A.ActionError("shortcut crashed"))
    try:
        for _ in range(3):
            am.execute(conn, aid, "manual")
    finally:
        acts.run_shortcut = orig
    notes = learning.apply(conn, learning.evaluate(conn), am.HelmExecutor(conn))
    assert "Turned off" in notes[0]
    assert conn.execute("SELECT status FROM automations WHERE id=?", (aid,)).fetchone()[0] == "reverted"


def test_install_rollback_and_system_change_gate(conn, fhome):
    alias = AutomationSpec.model_validate({"title": "Alias", "trigger": {"type": "manual"},
                                           "steps": [{"action": "shell_alias", "name": "gs", "command": "git status"}]})
    with pytest.raises(am.InstallError):
        am.install(conn, alias, PROF, approve_system_changes=False)                    # ~/.zshrc needs a yes
    aid = am.install(conn, alias, PROF, approve_system_changes=True)
    assert "added by HELM" in (fhome / ".zshrc").read_text()
    am.turn_off(conn, aid)
    assert "added by HELM" not in (fhome / ".zshrc").read_text()
    assert "gs=" not in (fhome / ".helm_aliases.zsh").read_text()


def test_daily_trigger_runs_once_per_day(cfg, conn, fhome):
    spec = AutomationSpec.model_validate({"title": "Archive", "trigger": {"type": "daily", "at": "00:00"},
                                          "steps": [{"action": "move_files_rule", "source": "Downloads",
                                                     "dest": "Documents/Archive", "existing": False}]})
    am.install(conn, spec, PROF, approve_system_changes=False)
    old_file(fhome / "Downloads/a.txt")
    r = am.Runner(cfg.db_path)
    assert r.tick() == 1
    old_file(fhome / "Downloads/b.txt")
    assert r.tick() == 0                                                               # already ran today


# ---- builder ----------------------------------------------------------------------------

def tool_input(**kw):
    base = {"title": "File school PDFs", "description": "d", "trigger_type": "file_appears", "trigger_at": "",
            "steps": [{"action": "move_files_rule",
                       "params_json": json.dumps({"source": "Downloads", "dest": "{{dest}}", "match": {"extensions": [".pdf"]}})}],
            "needs_input": [{"key": "dest", "question": "Where?", "default": "Documents/School"}],
            "baseline_seconds_per_run": 25, "why_it_fits": "You keep moving PDFs into School."}
    base.update(kw)
    return base


def test_check_draft_accepts_fitting_design(fhome):
    assert builder.check_draft(tool_input(), PROF) is None


def test_check_draft_sends_problems_back(fhome):
    bad = tool_input(steps=[{"action": "open_apps", "params_json": '{"apps": ["Photoshop"]}'}], trigger_type="manual")
    assert "doesn't fit" in builder.check_draft(bad, PROF)
    code = tool_input(steps=[{"action": "move_files_rule", "params_json": '{"source": "Downloads", "dest": "/etc"}'}])
    assert "invalid" in builder.check_draft(code, PROF) or "fit" in builder.check_draft(code, PROF)


def test_build_with_claude_returns_draft_with_inputs(fhome):
    calls = []
    def fake_loop(**kw):
        calls.append(kw)
        assert kw["check"](tool_input()) is None
        return tool_input(), {}
    d = builder.build_with_claude("payload", PROF, fake_loop, model="m", effort="high", max_searches=0, env_file=None)
    assert d.inputs[0]["key"] == "dest" and d.why
    spec = d.finalize({"dest": "Documents/School"})
    assert spec.steps[0].dest == "Documents/School" and spec.built_by == "claude"
    with pytest.raises(ValueError):
        d.finalize({})


def test_offline_template_for_download_rec(conn, fhome):
    conn.execute("INSERT INTO patterns (signature, kind, tokens, description, first_seen, last_seen) VALUES "
                 "('s','download_then_file', ?, 'moved .pdf', 0, 0)", (json.dumps(["file:moved:Downloads>Documents/sub:.pdf"]),))
    conn.execute("INSERT INTO detections (session_id, recipe_id, confidence, minutes_per_week, evidence, created_at) "
                 "VALUES (NULL,'local:download_then_file',0.8,10,'{}',0)")
    conn.execute("INSERT INTO recommendations (source, detection_id, text, score, created_at, details) VALUES "
                 "('observed',1,'t',1,0,?)", (json.dumps({"title": "Auto-file your downloads", "evidence_refs": ["pattern:1"]}),))
    d = builder.template_draft(conn, 1, PROF)
    spec = d.finalize({i["key"]: i["default"] for i in d.inputs})
    assert spec.steps[0].match.extensions == [".pdf"] and spec.steps[0].dest == "Documents/PDFs"


def test_memory_facts_capture_decisions_and_outcomes(conn, fhome):
    conn.execute("INSERT INTO recommendations (source, play_id, text, score, created_at, details) "
                 "VALUES ('consultant','x','t',1,0,'{\"title\": \"Use Raycast\"}')")
    from helm import consultant
    consultant.decide(conn, 1, "denied", note="I don't want new apps", not_useful=True)
    aid = am.install(conn, pdf_rule(), PROF, approve_system_changes=False)
    am.turn_off(conn, aid, reason="moved the wrong files")
    f = memory.facts(conn)
    assert any("not useful" in x and "Raycast" in x and "new apps" in x for x in f)
    assert any("File PDFs" in x and "moved the wrong files" in x for x in f)


def test_purge_removes_automation_config(cfg, fhome):
    from helm import maintenance
    from helm.db import connect
    with connect(cfg.db_path) as conn:
        alias = AutomationSpec.model_validate({"title": "Alias", "trigger": {"type": "manual"},
                                               "steps": [{"action": "shell_alias", "name": "gs", "command": "git status"}]})
        am.install(conn, alias, PROF, approve_system_changes=True)
    maintenance.purge_everything(cfg)
    assert "added by HELM" not in (fhome / ".zshrc").read_text()


def test_list_placeholder_answers_split_on_commas(fhome):
    raw = builder._raw_from_tool(tool_input(steps=[{"action": "move_files_rule", "params_json": json.dumps(
        {"source": "Downloads", "dest": "Documents/School",
         "match": {"extensions": [".pdf"], "name_contains": ["{{kw}}"]}})}],
        needs_input=[{"key": "kw", "question": "?", "default": "lecture, hw"}]))
    spec = builder.Draft(raw, [{"key": "kw", "question": "?", "default": "lecture, hw"}]).finalize({"kw": "lecture, hw, syllabus"})
    assert spec.steps[0].match.name_contains == ["lecture", "hw", "syllabus"]


def test_plan_warns_about_likely_misfiles(fhome):
    (fhome / "Documents/Taxes").mkdir()
    old_file(fhome / "Downloads/w2-tax-form.pdf")
    old_file(fhome / "Downloads/lecture-3.pdf")
    p = am.plan(pdf_rule(existing=True))
    assert any("w2-tax-form.pdf" in w and "Documents/Taxes" in w for w in p.warnings)
    assert not any("lecture-3.pdf" in w for w in p.warnings)
    assert "Heads-up" in p.text()


def test_builder_sends_misfile_warnings_back_to_claude(fhome):
    (fhome / "Documents/Taxes").mkdir()
    old_file(fhome / "Downloads/w2-tax-form.pdf")
    broad = tool_input(needs_input=[], steps=[{"action": "move_files_rule", "params_json": json.dumps(
        {"source": "Downloads", "dest": "Documents/School", "match": {"extensions": [".pdf"]}})}])
    assert "Narrow the match" in builder.check_draft(broad, PROF)
