"""Everyday actions (Reminders, Calendar, Notes, notify, quit apps, open folder) + live recommendations."""
import json

import pytest

from helm import actions as A, automations as am, learning, live_recs, local_recs, state, agent_context
from helm.automations import AutomationSpec
from helm.cli import analyze_and_save

from test_agent_pipeline import record
from test_automations import PROF, fhome  # noqa: F401  (fixture)
from test_patterns import download_and_file, lookup_loop


@pytest.fixture
def osa(monkeypatch):
    """Fake AppleScript: records every call, returns made-up ids. Nothing touches real apps."""
    calls, n = [], {"i": 0}

    def fake(script, args, timeout=30):
        calls.append((script, list(args)))
        n["i"] += 1
        if script is A._EVENT:
            return f"EV{n['i']}\nWork"
        if script in (A._DELETE_EVENT, A._DELETE_NOTE, A._DELETE_REMINDER):
            return "1"
        return f"ID{n['i']}"
    monkeypatch.setattr(A, "_osa", fake)
    return calls


def spec(steps, trigger="manual"):
    return AutomationSpec.model_validate({"title": "Everyday", "trigger": {"type": trigger}, "steps": steps})


# ---- validation ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"action": "quit_apps", "apps": ["Finder"]},
    {"action": "quit_apps", "apps": ["HELM"]},
    {"action": "quit_apps", "apps": ['Slack"; do shell script "rm']},
    {"action": "reminder", "title": "x", "due_at": "25:00"},
    {"action": "calendar_block", "title": "Focus", "start": "09:00", "minutes": 2, "days": ["MO"]},
    {"action": "calendar_block", "title": "Focus", "start": "09:00", "minutes": 60, "days": ["XX"]},
])
def test_everyday_params_are_validated(bad):
    with pytest.raises(Exception):
        spec([bad])


def test_calendar_block_cant_be_scheduled_daily():
    with pytest.raises(Exception):
        spec([{"action": "calendar_block", "title": "Focus", "start": "09:00", "minutes": 60, "days": ["MO"]}], "daily")


def test_values_are_passed_as_arguments_never_spliced_into_the_script(osa):
    evil = 'Pay rent" & (do shell script "touch /tmp/pwned") & "'
    A.create_reminder(A.Reminder(title=evil))
    script, args = osa[0]
    assert evil not in script and args[0] == evil


def test_next_occurrence_math():
    import time
    mon_8am = time.mktime((2026, 11, 23, 8, 0, 0, 0, 0, -1))   # a Monday
    assert A._day_and_secs("09:30", ["MO"], mon_8am) == (0, 9 * 3600 + 1800)          # later today
    assert A._day_and_secs("07:00", ["MO", "WE"], mon_8am) == (2, 7 * 3600)          # passed → Wednesday
    assert A._day_and_secs("07:00", None, mon_8am) == (1, 7 * 3600)                  # tomorrow


# ---- preview, checks, run, undo -----------------------------------------------------------

def test_plan_and_checks_explain_everyday_steps(fhome):
    sp = spec([{"action": "reminder", "title": "Review inbox", "due_at": "17:00"},
               {"action": "calendar_block", "title": "Deep work", "start": "09:00", "minutes": 90,
                "days": ["MO", "TU", "WE", "TH", "FR"]},
               {"action": "open_folder", "folder": "Documents/School"}])
    text = am.plan(sp).text()
    assert "Review inbox" in text and "every weekday, 09:00–10:30" in text and "undo" in text
    labels = [c["label"] for c in am.checks(sp, PROF)]
    assert any("HELM may control Reminders" in l for l in labels)
    assert am.verify(sp, PROF) == []
    bad = spec([{"action": "open_folder", "folder": "Documents/Nope"}])
    assert am.verify(bad, PROF)


def test_runs_record_what_they_create_and_undo_removes_it(conn, fhome, osa):
    sp = spec([{"action": "reminder", "title": "Standup notes for {date}"},
               {"action": "create_note", "title": "Log {date}", "body": "Wins:\n\nBlockers:"},
               {"action": "notify", "title": "Stretch", "message": "Stand up for a minute"},
               {"action": "calendar_block", "title": "Focus", "start": "09:00", "minutes": 60, "days": ["MO"]}])
    aid = am.install(conn, sp, PROF, approve_system_changes=False)
    assert conn.execute("SELECT kind FROM automation_items WHERE automation_id=?", (aid,)).fetchall()[0][0] \
        == "calendar_event"                                                        # block created once, at install
    am.execute(conn, aid, "manual")
    am.execute(conn, aid, "manual")
    kinds = [r[0] for r in conn.execute("SELECT kind FROM automation_items WHERE automation_id=?", (aid,))]
    assert sorted(kinds) == ["calendar_event", "note", "note", "reminder", "reminder"]
    assert "{date}" not in json.dumps([c[1] for c in osa])                        # date filled in
    note_html = next(a for s, a in osa if s is A._NOTE)[0]
    assert "<h1>Log " in note_html and "Blockers:" in note_html

    r = am.undo_everything(conn, aid)
    assert r["items_removed"] == 5 and not r["problems"]
    assert conn.execute("SELECT COUNT(*) FROM automation_items WHERE removed_at IS NULL").fetchone()[0] == 0


def test_turn_off_removes_the_calendar_block_and_reenable_restores_it(conn, fhome, osa):
    sp = spec([{"action": "calendar_block", "title": "Focus", "start": "09:00", "minutes": 60, "days": ["MO"]},
               {"action": "quit_apps", "apps": ["Notes"]}])
    aid = am.install(conn, sp, PROF, approve_system_changes=False)
    am.turn_off(conn, aid)
    live = "SELECT COUNT(*) FROM automation_items WHERE kind='calendar_event' AND removed_at IS NULL"
    assert conn.execute(live).fetchone()[0] == 0
    conn.execute("UPDATE automations SET status='reverted' WHERE id=?", (aid,))
    learning.reenable(conn, aid, am.HelmExecutor(conn))
    assert conn.execute(live).fetchone()[0] == 1


def test_failed_install_removes_what_it_already_created(conn, fhome, osa, monkeypatch):
    sp = spec([{"action": "calendar_block", "title": "A", "start": "09:00", "minutes": 60, "days": ["MO"]},
               {"action": "calendar_block", "title": "B", "start": "10:00", "minutes": 60, "days": ["MO"]}])
    real = A.create_calendar_block

    def second_fails(step, now=None):
        if step.title == "B":
            raise A.ActionError("Calendar said no")
        return real(step, now)
    monkeypatch.setattr(A, "create_calendar_block", second_fails)
    with pytest.raises(am.InstallError):
        am.install(conn, sp, PROF, approve_system_changes=False)
    assert any(s is A._DELETE_EVENT for s, _ in osa)


def test_builder_knows_the_everyday_actions():
    from helm import builder
    for a in A.EVERYDAY:
        assert a in builder.ACTIONS and f"  {a}" in builder.BUILD_SYSTEM


# ---- live (mid-session) recommendations ---------------------------------------------------

@pytest.fixture
def watching(conn):
    state.start(conn, 15, now=1)
    record(conn, download_and_file(1000, 2))
    return conn


def test_no_live_rec_in_the_first_minutes(watching):
    state.add_active(watching, 1, 60)
    assert live_recs.check(watching, 1, now=2000) is None


def test_live_rec_appears_once_a_habit_is_clear(watching):
    state.add_active(watching, 1, 600)
    got = live_recs.check(watching, 1, now=2000)
    assert got and got["title"] == "Auto-file your downloads"
    assert "Downloads" not in got["notify"] and ".pdf" not in got["notify"]       # generic notification
    rec = watching.execute("SELECT * FROM recommendations WHERE id=?", (got["rec_id"],)).fetchone()
    assert json.loads(rec["details"])["generator"] == "live" and rec["status"] == "pending"
    assert live_recs.check(watching, 1, now=2010) is None                          # same habit: never twice


def test_live_recs_are_rate_limited_and_capped(watching):
    state.add_active(watching, 1, 600)
    assert live_recs.check(watching, 1, now=2000)
    record(watching, lookup_loop(3000, 6))
    assert live_recs.check(watching, 1, now=2100) is None                          # too soon
    second = live_recs.check(watching, 1, now=2000 + live_recs.GAP_S + 1)
    assert second is not None
    assert live_recs.check(watching, 1, now=9999) is None                          # max per session


def test_session_end_doesnt_repeat_what_was_spotted_live(watching):
    state.add_active(watching, 1, 600)
    assert live_recs.check(watching, 1, now=2000)
    state.stop(watching, now=3000)
    analyze_and_save(watching, 1)
    titles = [json.loads(r["details"])["title"] for r in watching.execute("SELECT details FROM recommendations")]
    assert titles.count("Auto-file your downloads") == 1
