import json

import pytest

from helm import consultant, state
from helm.db import record_event
from helm.profile import TEMPLATE, ensure_profile, load_profile
from helm.schema import Event


def rec(title="Use Claude Code hooks", **kw):
    base = dict(title=title, category="coding_workflow", what_it_is="x", why_for_you="y",
                setup_steps=["a", "b"], setup_minutes=15, minutes_saved_per_week=60,
                confidence=0.8, cost="free", data_leaves_mac=False, sources=["https://example.com"],
                based_on="profile", evidence="", evidence_refs=[])
    base.update(kw)
    return base


@pytest.fixture
def profile(home):
    ensure_profile(home / "profile.yaml")
    return load_profile(home / "profile.yaml")


def test_template_profile_is_valid(profile):
    assert "VS Code" in profile.apps and profile.repetitive_tasks == ""


def test_payload_never_contains_observed_activity(conn, profile):
    state.start(conn, 15)
    record_event(conn, Event(kind="window_title", app="com.google.Chrome",
                             data={"title": "SECRET-WINDOW-TITLE", "domain": "secret-domain.example"}))
    payload = consultant.build_payload(profile, consultant.decided_titles(conn))
    assert "SECRET" not in payload and "secret-domain" not in payload
    assert "com.google.Chrome" not in payload  # bundle ids only come from events
    assert "Student developer" in payload


def test_run_stores_pending_recs_and_logs_payload(conn, profile):
    payload = consultant.build_payload(profile, [])
    fake = lambda pl: ([rec("Alpha"), rec("Bravo", minutes_saved_per_week=10), {"title": "bad"}],
                       {"input_tokens": 10, "output_tokens": 20})
    ids = consultant.run_consult(conn, payload, "m", fake)
    assert len(ids) == 2  # invalid item dropped
    rows = conn.execute("SELECT * FROM recommendations ORDER BY id").fetchall()
    assert all(r["source"] == "consultant" and r["status"] == "pending" for r in rows)
    assert rows[0]["score"] > rows[1]["score"]
    run = conn.execute("SELECT * FROM consult_runs").fetchone()
    assert run["payload"] == payload and run["n_recs"] == 2 and run["status"] == "ok"


def test_approve_deny_feedback_and_no_repeats(conn, profile):
    fake = lambda pl: ([rec("Alpha"), rec("Bravo")], {})
    a, b = consultant.run_consult(conn, "p", "m", fake)
    consultant.decide(conn, a, "approved", note="nice")
    consultant.decide(conn, b, "denied", not_useful=True)
    fb = [tuple(r) for r in conn.execute("SELECT recommendation_id, response, note FROM feedback ORDER BY id")]
    assert fb == [(a, "approved", "nice"), (b, "not_useful", None)]
    with pytest.raises(ValueError):
        consultant.decide(conn, a, "denied")  # decisions are final
    # decided titles go into the next payload, and repeats aren't stored again
    assert consultant.decided_titles(conn) == ["Alpha", "Bravo"]
    assert "already_decided" in consultant.build_payload(profile, ["Alpha", "Bravo"])
    assert consultant.run_consult(conn, "p", "m", lambda pl: ([rec("Alpha"), rec("Charlie")], {})) != []
    titles = [json.loads(r[0])["title"] for r in conn.execute("SELECT details FROM recommendations")]
    assert titles.count("Alpha") == 1 and "Charlie" in titles


def test_failed_call_is_recorded(conn):
    def boom(pl):
        raise consultant.ConsultError("nope")
    with pytest.raises(consultant.ConsultError):
        consultant.run_consult(conn, "p", "m", boom)
    assert conn.execute("SELECT status FROM consult_runs").fetchone()[0] == "error"


def test_schema_enforces_source_links(conn):
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO recommendations (source, text, score, created_at) VALUES ('consultant','t',1,0)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO recommendations (source, play_id, text, score, created_at, status)"
                     " VALUES ('consultant','x','t',1,0,'accepted')")


def test_score_prefers_easy_high_value():
    assert consultant.score(0.8, 60, 5) > consultant.score(0.8, 60, 120)
    assert consultant.score(0.9, 60, 15) > consultant.score(0.5, 60, 15)


def test_submit_tool_schema_matches_model():
    props = consultant.SUBMIT_TOOL["input_schema"]["properties"]["recommendations"]["items"]
    assert set(props["required"]) == set(consultant.ConsultantRec.model_fields) == set(props["properties"])
