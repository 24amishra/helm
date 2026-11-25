import json
from types import SimpleNamespace as NS

import pytest

from helm import consultant, state
from helm.browser import reduce_url
from helm.capture import FolderWatcher, Probes, Sampler, sanitize_title
from helm.db import connect, read_state
from helm.privacy import NeverWatch
from helm.summary import summarize

CHROME, CODE, PW = "com.google.Chrome", "com.microsoft.VSCode", "com.apple.Passwords"
NAMES = {CHROME: "Google Chrome", CODE: "Code", PW: "Passwords", "com.apple.Terminal": "Terminal"}


class FakeMac:
    def __init__(self):
        self.app, self.url, self.incognito, self.idle, self.clip = CODE, None, False, 0.0, 0
        self.title = "capture.py — helm — Visual Studio Code"
        self.chrome_calls = 0

    def snapshot(self):
        return NS(bundle_id=self.app, app_name=NAMES[self.app], pid=1, idle_s=self.idle, clipboard_count=self.clip)

    def chrome_tab(self):
        self.chrome_calls += 1
        return (self.incognito, self.url) if self.url else None

    def window_title(self, pid):
        return self.title


@pytest.fixture
def rig(cfg, home):
    mac = FakeMac()
    s = Sampler(cfg.db_path, NeverWatch.load(home / "nw.yaml"),
                Probes(mac.snapshot, mac.chrome_tab, mac.window_title))
    return mac, s


def events(cfg, kind=None):
    with connect(cfg.db_path) as c:
        q = "SELECT kind, app, data FROM events" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
        return [(r[0], r[1], json.loads(r[2])) for r in c.execute(q, (kind,) if kind else ())]


def test_reduce_url_never_keeps_paths():
    assert reduce_url("https://github.com/24amishra/helm/pull/3?x=1") == ("github.com", "pull-request")
    assert reduce_url("https://docs.google.com/spreadsheets/d/abc/edit") == ("docs.google.com", "sheet-edit")
    assert reduce_url("https://www.google.com/search?q=secret+thing") == ("google.com", "search")
    assert reduce_url("https://docs.python.org/3/library/os.html") == ("docs.python.org", "docs")
    assert reduce_url("chrome://settings") is None


def test_sanitize_title():
    t = sanitize_title("Inbox — me@school.edu — /Users/agastya/secret/plan.md — 1234567")
    assert "me@school.edu" not in t and "/Users" not in t and "1234567" not in t and "plan.md" in t


def test_nothing_probed_when_off_or_user_paused(cfg, rig):
    mac, s = rig
    s.tick(now=1)
    assert events(cfg) == []
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=1)
        state.pause(c, "user", now=1)
    mac.app, mac.url = CHROME, "https://github.com"
    s.tick(now=2)
    assert events(cfg) == [] and mac.chrome_calls == 0


def test_capture_emits_changes_only(cfg, rig):
    mac, s = rig
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    for t in range(1, 4):
        s.tick(now=t)
    mac.app, mac.url = CHROME, "https://github.com/a/b/pull/1"
    s.tick(now=5)
    mac.clip = 2
    s.tick(now=6)
    kinds = [e[0] for e in events(cfg)]
    assert kinds == ["app_focus", "window_title", "app_focus", "browser_nav", "clipboard_change"]
    nav = events(cfg, "browser_nav")[0][2]
    assert nav == {"domain": "github.com", "page_type": "pull-request"}
    assert all("title" not in e[2] for e in events(cfg) if e[1] == CHROME)  # no browser page titles


def test_never_watch_app_and_incognito_autopause_and_resume(cfg, rig):
    mac, s = rig
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    s.tick(now=1)
    mac.app, mac.clip = PW, 5  # copying a password in Passwords...
    s.tick(now=2)
    with connect(cfg.db_path) as c:
        st = read_state(c)
    assert st.state == "paused" and st.blocked_by == "Passwords"
    mac.app = CODE
    s.tick(now=3)
    with connect(cfg.db_path) as c:
        assert read_state(c).state == "watching"
    s.tick(now=4)
    assert events(cfg, "clipboard_change") == []  # the copy inside Passwords is never counted
    mac.app, mac.url, mac.incognito = CHROME, "https://example.com", True
    s.tick(now=5)
    with connect(cfg.db_path) as c:
        assert read_state(c).blocked_by == "a private window"
    assert not any(e[2].get("domain") == "example.com" for e in events(cfg))
    mac.url, mac.incognito = "https://chase.com/login", False
    s.tick(now=6)
    with connect(cfg.db_path) as c:
        assert read_state(c).blocked_by == "a never-watch site"
    assert not any("chase" in json.dumps(e) for e in events(cfg))


def test_folder_watcher_tracks_moves_without_names(home):
    dl, docs = home / "Downloads", home / "Documents"
    (docs / "School").mkdir(parents=True)
    dl.mkdir()
    fw = FolderWatcher(home)
    fw.poll()
    (dl / "essay-draft.crdownload").write_text("x")
    assert fw.poll() == []  # temp download file ignored
    (dl / "essay-draft.crdownload").rename(dl / "essay-draft.pdf")
    assert fw.poll() == [{"op": "downloaded", "folder": "Downloads", "sub": False, "ext": ".pdf"}]
    (dl / "essay-draft.pdf").rename(docs / "School" / "essay-draft.pdf")
    ev = fw.poll()
    assert ev == [{"op": "moved", "from_folder": "Downloads", "from_sub": False,
                   "folder": "Documents", "sub": True, "ext": ".pdf"}]
    assert "essay" not in json.dumps(ev)


def run_ticks(s, start, end):
    for t in range(start, end):
        s.tick(now=t)


def test_summary_minutes_switches_and_cloud_safety(cfg, rig):
    mac, s = rig
    mac.title = "plan.md — me@x.com — Visual Studio Code"
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    run_ticks(s, 0, 60)                              # Code 0..61
    mac.clip = 1; run_ticks(s, 60, 61)               # copy in Code
    mac.app, mac.url = CHROME, "https://stackoverflow.com/questions/1"
    run_ticks(s, 61, 121)                            # Chrome 61..181
    with connect(cfg.db_path) as c:
        state.pause(c, now=121)
    run_ticks(s, 121, 151)                           # paused: probes nothing
    with connect(cfg.db_path) as c:
        state.resume(c, now=151)
    run_ticks(s, 151, 181)
    mac.app = CODE; run_ticks(s, 181, 300)           # Code 181..300
    mac.idle = 100; run_ticks(s, 300, 400)           # idle since 100s ago
    with connect(cfg.db_path) as c:
        state.stop(c, now=400)
        summ = summarize(c, 1)
        active = c.execute("SELECT active_seconds FROM sessions").fetchone()[0]
    assert summ["session"]["paused_minutes"] == 0.5
    apps = {a["app"]: a["active_minutes"] for a in summ["apps"]}
    assert apps["Google Chrome"] == 1.5                       # 120s - 30s paused
    assert apps["Code"] == pytest.approx((61 + 119 - 100) / 60, abs=0.05)  # minus retro idle
    assert active == pytest.approx(60 + 1 + 60 + 30 + 119, abs=3)  # sampler's own active clock
    assert summ["app_switches"] == 2
    assert summ["clipboard"]["copy_then_switch"] == [{"copied_in": "Code", "switched_to": "Google Chrome", "count": 1}]
    assert summ["chrome"]["domains"][0]["domain"] == "stackoverflow.com"
    blob = json.dumps(summ)
    for leaked in ("plan.md", "me@x.com", "com.microsoft", "questions"):
        assert leaked not in blob


def test_sleep_gap_is_idle_not_work(cfg, rig):
    mac, s = rig
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    run_ticks(s, 0, 30)
    run_ticks(s, 3630, 3660)                         # lid closed for an hour
    with connect(cfg.db_path) as c:
        state.stop(c, now=3660)
        summ = summarize(c, 1)
        active = c.execute("SELECT active_seconds FROM sessions").fetchone()[0]
    assert summ["session"]["active_minutes"] < 1.1 and summ["session"]["idle_minutes"] >= 59
    assert active < 70


def test_locked_screen_probes_nothing(cfg, home):
    mac = FakeMac()
    locked = {"v": False}
    s = Sampler(cfg.db_path, NeverWatch.load(home / "nw.yaml"),
                Probes(mac.snapshot, mac.chrome_tab, mac.window_title, screen_locked=lambda: locked["v"]))
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    run_ticks(s, 0, 10)
    locked["v"] = True
    mac.app, mac.url = CHROME, "https://github.com"
    run_ticks(s, 10, 20)
    assert mac.chrome_calls == 0 and events(cfg, "browser_nav") == []
    with connect(cfg.db_path) as c:
        assert c.execute("SELECT active_seconds FROM sessions").fetchone()[0] <= 11


def test_failing_probes_never_stop_capture(cfg, home):
    mac = FakeMac()
    def boom(*a):
        raise RuntimeError("AX exploded")
    s = Sampler(cfg.db_path, NeverWatch.load(home / "nw.yaml"), Probes(mac.snapshot, boom, boom))
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    run_ticks(s, 0, 5)
    mac.app, mac.url = CHROME, "https://github.com"
    run_ticks(s, 5, 10)
    assert s.stats["errors"]["window_title"] >= 1 and s.stats["errors"]["chrome_tab"] >= 1
    assert [e[0] for e in events(cfg)] == ["app_focus", "app_focus"]  # still capturing
    with connect(cfg.db_path) as c:
        assert read_state(c).state == "watching"


def test_folder_thread_forgets_changes_made_while_paused(cfg, home):
    from helm.capture import FolderThread
    dl = home / "Downloads"; dl.mkdir()
    ft = FolderThread(cfg.db_path, FolderWatcher(home))
    with connect(cfg.db_path) as c:
        state.start(c, 15)
    ft.step(); (dl / "a.pdf").write_text("x"); ft.step()
    assert len(events(cfg, "file_event")) == 1
    with connect(cfg.db_path) as c:
        state.pause(c)
    ft.step(); (dl / "private.pdf").write_text("x"); ft.step()
    with connect(cfg.db_path) as c:
        state.resume(c)
    ft.step(); ft.step()                              # re-baselines; no leak
    assert len(events(cfg, "file_event")) == 1


def test_consult_with_session_requires_grounded_rec(cfg, rig):
    from test_consultant import rec
    mac, s = rig
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    s.tick(now=0)
    with connect(cfg.db_path) as c:
        state.stop(c, now=60)
        with pytest.raises(consultant.ConsultError):
            consultant.run_consult(c, "p", "m", lambda pl: ([rec("Profile only")], {}), session_id=1)
        ids = consultant.run_consult(c, "p", "m", lambda pl: (
            [rec("Profile only"), rec("Batch your lookups", based_on="observed_session",
                                      evidence="23 switches Chrome→Code")], {}), session_id=1)
        d = json.loads(c.execute("SELECT details FROM recommendations WHERE id=?", (ids[1],)).fetchone()[0])
    assert d["session_id"] == 1 and d["based_on"] == "observed_session"
