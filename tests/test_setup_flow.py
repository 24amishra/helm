"""The Set it up flow: confirm → building stages → inputs → preview → install → done → try it out."""
import json

import pytest

from helm import builder, setup_flow, system_profile as sp
from helm.automations import Runner

from test_automations import PROF, fhome, old_file, tool_input  # noqa: F401


@pytest.fixture
def flow_env(cfg, conn, fhome, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sp, "load", lambda home, refresh=False, home_=None: PROF)
    conn.execute("INSERT INTO recommendations (source, play_id, text, score, created_at, details) VALUES "
                 "('consultant','x','t',1,0,?)", (json.dumps({"title": "File class PDFs", "why_for_you": "You moved 3 PDFs by hand."}),))
    return cfg


def make(cfg, design):
    states = []
    f = setup_flow.SetupFlow(cfg, 1, states.append, design=design, run_async=lambda fn: fn())
    return f, states


def fake_design(**kw):
    def design(payload, prof):
        assert "File class PDFs" in payload            # the recommendation is what gets designed
        return builder.Draft(builder._raw_from_tool(tool_input(**kw)), tool_input(**kw)["needs_input"],
                             why="Fits your School folder.")
    return design


def test_full_flow_to_try_it(flow_env, fhome):  # noqa: F811
    f, states = make(flow_env, fake_design())
    f.open()
    assert states[-1]["screen"] == "confirm" and "File class PDFs" in states[-1]["payload"]
    f.build()
    seen = [s["screen"] for s in states]
    assert "building" in seen and states[-1]["screen"] == "inputs"
    assert any(st["state"] == "active" for s in states for st in s["stages"] if st["key"] == "design")
    f.answer_inputs({"dest": "Documents/School"})
    assert states[-1]["screen"] == "preview" and states[-1]["plan"]
    f.install()
    done = states[-1]
    assert done["screen"] == "done" and done["automation_id"] and "Drop or download a .pdf" in done["try_hint"]
    assert all(st["state"] == "done" for st in done["stages"])

    opened = []
    f._async = lambda fn: None                       # don't start the watcher thread yet
    f.try_it(open_folders=opened.extend)
    assert states[-1]["screen"] == "trying" and len(opened) == 2
    old_file(fhome / "Downloads/lecture-4.pdf")
    runner = Runner(flow_env.db_path)
    f._watch_for_run(f.automation_id, timeout_s=5, poll_s=0, tick=runner.tick)
    tried = states[-1]
    assert tried["screen"] == "tried" and tried["tried_ok"] and "lecture-4.pdf" in tried["tried_text"]
    assert tried["saved"]

    f.undo()
    assert states[-1]["screen"] == "undone" and (fhome / "Downloads/lecture-4.pdf").exists()


def test_design_failure_falls_back_or_reports(flow_env):
    def boom(payload, prof):
        raise RuntimeError("API down")
    f, states = make(flow_env, boom)
    f.open(); f.build()
    err = states[-1]
    assert err["screen"] == "error" and err["can_retry"]
    assert "API down" not in err["error"] and "API down" in err["error_detail"]   # plain headline, detail kept
    assert any(st["state"] == "failed" for st in err["stages"])


def test_try_again_after_a_failed_design(flow_env, fhome):  # noqa: F811
    attempts = {"n": 0}
    good = fake_design()
    def flaky(payload, prof):
        attempts["n"] += 1
        if attempts["n"] == 1:
            from helm.consultant import ConsultError
            raise ConsultError("model's result was rejected after 2 correction(s): ...", "rejected")
        return good(payload, prof)
    f, states = make(flow_env, flaky)
    f.open(); f.build()
    assert states[-1]["screen"] == "error" and "safety checks" in states[-1]["error"]
    f.retry()
    assert states[-1]["screen"] == "inputs"                                       # second try succeeds
    assert all(st["state"] != "failed" for st in states[-1]["stages"])


def test_unfit_design_never_reaches_install(flow_env):
    d = fake_design(steps=[{"action": "open_apps", "params_json": '{"apps": ["Photoshop"]}'}],
                    trigger_type="manual", needs_input=[])
    f, states = make(flow_env, d)
    f.open(); f.build()
    assert states[-1]["screen"] == "error" and "Photoshop" in states[-1]["error"]
    assert f.automation_id is None


def test_system_change_needs_the_checkbox(flow_env, fhome):  # noqa: F811
    d = fake_design(steps=[{"action": "shell_alias", "params_json": '{"name": "gs", "command": "git status"}'}],
                    trigger_type="manual", needs_input=[])
    f, states = make(flow_env, d)
    f.open(); f.build()
    assert states[-1]["system_changes"]
    f.install(allow_system_changes=False)
    assert states[-1]["screen"] == "preview" and states[-1]["error"]
    f.install(allow_system_changes=True)
    assert states[-1]["screen"] == "done"
    f.try_it()                                        # manual trigger: runs right away
    assert states[-1]["screen"] == "tried"
