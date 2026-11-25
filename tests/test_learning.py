import json

from helm import learning, state
from helm.db import record_event
from helm.patterns import save_patterns, Pattern
from helm.schema import Event

TOKS = ("file:downloaded:Downloads:.pdf", "app:Finder", "file:moved:Downloads>Documents/sub:.pdf")


class SpyExecutor:
    def __init__(self):
        self.calls = []
    def install(self, a): self.calls.append(("install", a["id"]))
    def uninstall(self, a): self.calls.append(("uninstall", a["id"]))


def setup(conn, baseline=40.0):
    state.start(conn, 60, now=0)
    state.stop(conn, now=10)
    save_patterns(conn, 1, [Pattern(TOKS, 3, baseline)], active_minutes=10, now=10)
    return learning.create_automation(conn, title="File PDFs into Documents", pattern_id=1,
                                      template_id="move_rule", params={}, undo={}, baseline_seconds=baseline, now=10)


def test_running_total_and_per_run_savings(conn):
    aid = setup(conn)
    for i in range(3):
        learning.record_run(conn, aid, 100 + i * 100, 102 + i * 100, attended=False)
    assert learning.time_saved(conn) == 3 * (40 - 2)
    assert learning.fmt_duration(learning.time_saved(conn)) == "1m"
    assert learning.evaluate(conn, now=1000) == []  # helping: keep


def test_reverts_when_it_adds_time(conn):
    aid = setup(conn, baseline=10)
    for i in range(3):
        learning.record_run(conn, aid, 100 + i * 100, 130 + i * 100)  # 30s attended vs 10s by hand
    ex = SpyExecutor()
    notes = learning.apply(conn, learning.evaluate(conn, now=1000), ex, now=1000)
    assert ex.calls == [("uninstall", aid)] and "Turned off" in notes[0]
    assert conn.execute("SELECT status FROM automations WHERE id=?", (aid,)).fetchone()[0] == "reverted"
    assert learning.time_saved(conn) < 0  # honest total
    learning.reenable(conn, aid, ex)
    assert ex.calls[-1] == ("install", aid)


def test_reverts_when_failing(conn):
    aid = setup(conn)
    learning.record_run(conn, aid, 100, 101)
    learning.record_run(conn, aid, 200, 205, outcome="failed")
    learning.record_run(conn, aid, 300, 305, outcome="undone")
    d = learning.evaluate(conn, now=1000)
    assert d[0].action == "revert" and "failed" in d[0].reason


def test_followups_reduce_savings_and_propose_extension(conn):
    aid = setup(conn)
    state.start(conn, 60, now=1000)
    for k in range(3):
        t = 1000 + k * 300
        learning.record_run(conn, aid, t, t + 1, attended=False)
        # the user still moves the file by hand 20s after each run
        record_event(conn, Event(kind="file_event", ts=t + 21, data={
            "op": "moved", "from_folder": "Downloads", "from_sub": False, "folder": "Documents", "sub": True, "ext": ".pdf"}))
    state.stop(conn, now=2000)
    learning.attribute_session(conn, 2)
    saved = [r[0] for r in conn.execute("SELECT saved_seconds FROM automation_runs")]
    assert saved == [40 - 1 - 20] * 3
    d = learning.evaluate(conn, now=2000)
    assert d[0].action == "extend" and "moved .pdf file" in d[0].reason
    notes = learning.apply(conn, d, SpyExecutor(), now=2000)
    assert "v2" in notes[0]
    assert learning.apply(conn, d, SpyExecutor(), now=2001) == []  # proposed once


def test_manual_fallback_reverts_ignored_automation(conn):
    aid = setup(conn)
    state.start(conn, 60, now=1000)
    t = 1000
    for _ in range(3):  # does the whole original task by hand 3x, never runs the automation
        for ts, kind, data in [(t, "file_event", {"op": "downloaded", "folder": "Downloads", "sub": False, "ext": ".pdf"}),
                               (t + 2, "app_focus", {"name": "Finder"}),
                               (t + 9, "file_event", {"op": "moved", "from_folder": "Downloads", "from_sub": False,
                                                      "folder": "Documents", "sub": True, "ext": ".pdf"})]:
            record_event(conn, Event(kind=kind, ts=ts, app="com.apple.finder" if kind == "app_focus" else None, data=data))
        t += 100
    state.stop(conn, now=2000)
    notes = learning.after_session(conn, 2, SpyExecutor(), now=2000)
    assert notes and "by hand 3x" in notes[0]


def test_v2_worse_than_v1_rolls_back(conn):
    v1 = setup(conn)
    for i in range(3):
        learning.record_run(conn, v1, 100 + i * 10, 101 + i * 10, attended=False)  # +39s each
    v2 = learning.create_automation(conn, title="v2", pattern_id=1, template_id="t", params={}, undo={},
                                    baseline_seconds=40, parent_id=v1, now=500)
    for i in range(3):
        learning.record_run(conn, v2, 600 + i * 10, 625 + i * 10)  # +15s each: worse than v1
    ex = SpyExecutor()
    notes = learning.apply(conn, learning.evaluate(conn, now=1000), ex, now=1000)
    assert ex.calls == [("uninstall", v2), ("install", v1)] and "Rolled" in notes[0]
    st = dict(conn.execute("SELECT id, status FROM automations").fetchall())
    assert st == {v1: "active", v2: "replaced"}
