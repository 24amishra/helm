"""The agent pipeline's guarantees, end to end (no network)."""
import json

import pytest

from helm import agent_context, consultant, maintenance, state
from helm.cli import analyze_and_save
from helm.db import record_event
from helm.profile import ensure_profile, load_profile
from helm.schema import Event

from test_patterns import download_and_file, lookup_loop
from test_consultant import rec


def record(conn, rows):
    for r in rows:
        record_event(conn, Event(kind=r["kind"], ts=r["ts"], app=r["app"], data=json.loads(r["data"])))


@pytest.fixture
def finished(conn):
    state.start(conn, 15, now=1)
    record(conn, lookup_loop(2, 4) + download_and_file(1000, 2))
    state.stop(conn, now=2000)
    analyze_and_save(conn, 1)
    return conn


def test_session_end_always_yields_specific_local_recs(finished):
    rows = finished.execute("SELECT * FROM recommendations WHERE source='observed'").fetchall()
    assert 1 <= len(rows) <= 3
    d = json.loads(rows[0]["details"])
    assert d["based_on"] == "observed_session" and d["evidence_refs"][0].startswith("pattern:")
    assert any(ch.isdigit() for ch in d["why_for_you"])          # cites this session's numbers
    analyze_and_save(finished, 1)                                  # idempotent
    assert finished.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0] == len(rows)


def test_agent_context_survives_raw_event_pruning(finished, home):
    before = agent_context.build(finished, 1)
    assert maintenance.prune(finished, 24, now=10 ** 7) > 0
    after = agent_context.build(finished, 1)
    assert after.summary == before.summary and after.refs == before.refs
    assert any(r.startswith("pattern:") for r in after.refs) and "files" in after.refs
    ensure_profile(home / "profile.yaml")
    payload = consultant.build_payload(load_profile(home / "profile.yaml"), [], after)
    assert "valid_evidence_refs" in payload and "observed_patterns" in payload
    for leaked in ("com.microsoft", "com.google", "/Users"):
        assert leaked not in payload


def test_hallucinated_evidence_is_rejected(finished):
    ctx = agent_context.build(finished, 1)
    real = sorted(r for r in ctx.refs if r.startswith("pattern:"))[0]
    fake_only = lambda pl: ([rec("Invented insight", based_on="observed_session", evidence_refs=["pattern:999"])], {})
    with pytest.raises(consultant.ConsultError):
        consultant.run_consult(finished, "p", "m", fake_only, session_id=1, ref_set=ctx.refs)
    mixed = lambda pl: ([rec("Invented insight", based_on="observed_session", evidence_refs=["app:Photoshop"]),
                         rec("Grounded insight", based_on="observed_session", evidence_refs=[real, "app:Nope"]),
                         rec("General tip")], {})
    ids = consultant.run_consult(finished, "p", "m", mixed, session_id=1, ref_set=ctx.refs)
    titles = {json.loads(r[0])["title"]: json.loads(r[0])["evidence_refs"]
              for r in finished.execute("SELECT details FROM recommendations WHERE source='consultant'")}
    assert len(ids) == 2 and "Invented insight" not in titles
    assert titles["Grounded insight"] == [real]                   # invalid ref stripped


def test_quiet_session_falls_back_to_switch_pair(conn):
    from test_patterns import focus
    state.start(conn, 15, now=0)
    rows, t = [], 0
    apps = [("com.microsoft.VSCode", "Code"), ("com.apple.Terminal", "Terminal")]
    for i in range(12):  # bounce, but with varying length so no clean repeated sequence? still a pair
        a = apps[i % 2]
        rows.append(focus(t, *a)); t += 20 + i
    record(conn, rows)
    state.stop(conn, now=t + 10)
    analyze_and_save(conn, 1)
    recs = conn.execute("SELECT details FROM recommendations").fetchall()
    assert recs and "switching between" in json.loads(recs[0][0])["why_for_you"]
