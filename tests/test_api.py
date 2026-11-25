"""The app API (what the window calls), without a window."""
import json
import time

import pytest

from helm import api as A, state
from helm.db import connect

from test_automations import PROF, fhome, old_file, tool_input  # noqa: F401
from test_phase_b import make_tree


class FakeApp:
    def __init__(self, cfg): self.cfg, self.started = cfg, []
    def start_session(self, m):
        with connect(self.cfg.db_path) as c:
            state.start(c, m)
    def toggle_pause(self, r):
        with connect(self.cfg.db_path) as c:
            st = state.read_state(c) if hasattr(state, "read_state") else None
            from helm.db import read_state
            st = read_state(c)
            state.pause(c, r) if st.state == "watching" else state.resume(c)
    def reload_never_watch(self): pass
    def before_purge(self): pass


@pytest.fixture
def api(cfg, home, monkeypatch, fhome):  # noqa: F811
    monkeypatch.setenv("HOME", str(fhome))
    monkeypatch.setattr(A.sp, "load", lambda h, refresh=False, home=None: PROF)
    events, results = [], {}
    a = A.Api(cfg, lambda e, d: events.append((e, d)), lambda i, r: results.__setitem__(i, r), app=FakeApp(cfg))
    a.events, a.results = events, results
    return a


def call(api, method, **args):
    api.dispatch(1, method, args)
    for _ in range(200):
        if 1 in api.results:
            break
        time.sleep(0.02)
    r = api.results.pop(1)
    assert r["ok"], r
    return r["result"]


def test_onboarding_flow(api, fhome):
    st = call(api, "get_state")
    assert st["onboarded"] is False and {r["key"] for r in st["roles"]} >= {"teacher", "smb"}
    prof = call(api, "save_profile", role_key="teacher", role_detail="high-school chemistry", apps=["Google Chrome", "Notes"])
    assert prof["role"] == "Teacher or educator: high-school chemistry" and prof["apps"] == ["Google Chrome", "Notes"]
    make_tree(fhome)
    audit = call(api, "run_audit")
    assert audit["folders"]["Downloads"]["files"] >= 90 and audit["mac"]["apps"] == 3
    assert audit["first_recs"] >= 1                                  # the audit already yields suggestions
    recs = call(api, "list_recs")
    assert recs and recs[0]["from_audit"]
    call(api, "finish_onboarding")
    assert call(api, "get_state")["onboarded"] is True


def test_session_and_status(api):
    call(api, "start_session", minutes=2)
    s = call(api, "get_state")["status"]
    assert s["state"] == "watching" and s["target_s"] == 120
    assert call(api, "pause")["state"] == "paused"
    assert call(api, "stop")["state"] == "off"


def test_decide_and_setup_inside_the_window(api, fhome, monkeypatch):
    from helm import builder
    make_tree(fhome)
    call(api, "run_audit")
    rec = call(api, "list_recs")[0]
    monkeypatch.setattr(builder, "build_with_claude",
                        lambda payload, prof, loop, **kw: builder.Draft(builder._raw_from_tool(tool_input()), tool_input()["needs_input"], why="w"))
    (fhome / "Documents/School").mkdir(parents=True, exist_ok=True)
    call(api, "setup_open", rec_id=rec["id"])
    api.flow._async = lambda fn: fn()
    call(api, "setup_action", action="build")
    call(api, "setup_action", action="inputs", data={"answers": {"dest": "Documents/School"}})
    call(api, "setup_action", action="install", data={})
    screens = [d["screen"] for e, d in api.events if e == "setup"]
    assert screens[0] == "confirm" and "preview" in screens and screens[-1] == "done"
    autos = call(api, "list_automations")["automations"]
    assert autos and autos[0]["status"] == "active"
    assert call(api, "automation_action", automation_id=autos[0]["id"], action="off")["message"] == "Turned off."


def test_privacy_never_watch_and_purge(api):
    p = call(api, "never_watch", op="add", kind="app", value="Signal")
    assert "Signal" in p["yours"]["apps"]
    p = call(api, "never_watch", op="remove", kind="app", value="Signal")
    assert "Signal" not in p["yours"]["apps"]
    call(api, "start_session", minutes=2)
    call(api, "purge")
    assert call(api, "get_state")["status"]["state"] == "off"


def test_unknown_method_and_errors_resolve_cleanly(api):
    api.dispatch(7, "nope", {})
    assert api.results[7]["ok"] is False
    api.dispatch(8, "consult_preview", {})                           # no session yet → friendly error
    for _ in range(100):
        if 8 in api.results:
            break
        time.sleep(0.02)
    assert api.results[8]["ok"] is False and "session" in api.results[8]["error"].lower()
