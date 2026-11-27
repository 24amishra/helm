"""Background mode: settings, designing ahead (never installing), and reusing the stored design."""

import json

import pytest
from helm import background as B
from helm import builder
from helm import opportunities as O
from helm import system_profile as sp
from helm.api import Api
from helm.setup_flow import SetupFlow
from test_automations import PROF

NOTION = {
    "apps": set(),
    "domains": {"notion.so"},
    "claude_cli": True,
    "claude_app": False,
    "servers": set(),
}


@pytest.fixture
def rec(conn, monkeypatch):
    monkeypatch.setattr(sp, "load", lambda home, refresh=False, home_dir=None: PROF)
    conn.execute(
        "INSERT INTO sessions (started_at, planned_minutes, ends_at, target_active_seconds) VALUES (1,0,1,0)"
    )
    return O.generate(conn, 1, NOTION, now=5)[0]


def test_settings_default_off_and_are_clamped(home):
    assert (
        B.load(home)["background"] is False
        and B.load(home)["background_design"] is False
    )
    out = B.save(home, background=True, design_per_day=99, chunk_minutes=1)
    assert (
        out["background"] and out["design_per_day"] == 10 and out["chunk_minutes"] == 15
    )
    with pytest.raises(ValueError):
        B.save(home, install_without_asking=True)


def test_designs_ahead_but_never_installs(cfg, conn, rec):
    assert B.next_to_design(conn) == rec
    fake = lambda payload, prof: builder.Draft(O.template("claude_code_mcp:notion"), [])
    res = B.prebuild(cfg, rec, design=fake)
    assert res["ok"] and res["title"] == "Connect Notion to Claude Code"
    d = json.loads(
        conn.execute(
            "SELECT details FROM recommendations WHERE id=?", (rec,)
        ).fetchone()[0]
    )
    assert d["prebuilt"]["raw"]["title"] == "Connect Notion to Claude Code"
    assert (
        conn.execute("SELECT COUNT(*) FROM automations").fetchone()[0] == 0
    )  # nothing installed
    assert B.next_to_design(conn) is None  # not designed twice
    assert B.designs_today(conn) == 1


def test_a_failed_design_is_recorded_not_retried(cfg, conn, rec):
    def boom(payload, prof):
        raise RuntimeError("Claude unavailable")

    assert B.prebuild(cfg, rec, design=boom)["ok"] is False
    d = json.loads(
        conn.execute(
            "SELECT details FROM recommendations WHERE id=?", (rec,)
        ).fetchone()[0]
    )
    assert (
        "Claude unavailable" in d["prebuild_detail"] and B.next_to_design(conn) is None
    )


def test_setup_uses_the_stored_design_instead_of_asking_claude_again(cfg, conn, rec):
    B.prebuild(
        cfg,
        rec,
        design=lambda p, pr: builder.Draft(O.template("claude_code_mcp:notion"), []),
    )
    sent = []
    f = SetupFlow(cfg, rec, sent.append, run_async=lambda fn: fn(), pace_s=0)
    f.open()
    assert sent[-1]["prebuilt"] is True
    f.build()  # would call Claude if the stored design weren't used (no key in tests → error)
    assert f.screen == "preview" and f.spec.title == "Connect Notion to Claude Code"


def test_stop_turns_background_off(cfg, home):
    B.save(home, background=True)
    api = Api(cfg, lambda *a: None, lambda *a: None)
    api.m_stop()
    assert B.load(home)["background"] is False


def test_designing_ahead_needs_claude_connected(cfg, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    api = Api(cfg, lambda *a: None, lambda *a: None)
    with pytest.raises(ValueError):
        api.m_settings_set(background_design=True)
