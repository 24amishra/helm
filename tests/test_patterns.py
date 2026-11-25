import json

from helm import maintenance, state
from helm.db import record_event
from helm.patterns import analyze_session, known_recipes, list_patterns, mine, save_patterns, tokenize
from helm.schema import Event


def ev(ts, kind, app=None, **data):
    return {"ts": ts, "kind": kind, "app": app, "data": json.dumps(data)}


def focus(ts, app, name):
    return ev(ts, "app_focus", app, name=name)


CODE, CHROME, FINDER = "com.microsoft.VSCode", "com.google.Chrome", "com.apple.finder"


def lookup_loop(t0, n):
    """Old way: copy in Code → Chrome search → stackoverflow → back to Code, n times."""
    rows, t = [], t0
    for _ in range(n):
        rows += [ev(t, "clipboard_change", CODE, delta=1), focus(t + 2, CHROME, "Google Chrome"),
                 ev(t + 3, "browser_nav", CHROME, domain="google.com", page_type="search"),
                 ev(t + 8, "browser_nav", CHROME, domain="stackoverflow.com", page_type="q-and-a"),
                 focus(t + 40, CODE, "Code")]
        t += 90
    return rows


def download_and_file(t0, n):
    rows, t = [], t0
    for _ in range(n):
        rows += [ev(t, "file_event", None, op="downloaded", folder="Downloads", sub=False, ext=".pdf"),
                 focus(t + 5, FINDER, "Finder"),
                 ev(t + 30, "file_event", None, op="moved", from_folder="Downloads", from_sub=False,
                    folder="Documents", sub=True, ext=".pdf"),
                 focus(t + 35, CODE, "Code")]
        t += 300
    return rows


def normal_work(t0):
    """Ordinary varied work: nothing should fire."""
    rows = [focus(t0, CODE, "Code")]
    doms = ["github.com", "docs.python.org", "pypi.org", "news.ycombinator.com", "claude.ai"]
    for i, d in enumerate(doms):
        rows += [focus(t0 + 100 * i + 10, CHROME, "Google Chrome"),
                 ev(t0 + 100 * i + 11, "browser_nav", CHROME, domain=d, page_type="page"),
                 focus(t0 + 100 * i + 60, CODE, "Code")]
    return rows


def test_tokens_are_abstract():
    eps = tokenize(download_and_file(0, 1) + lookup_loop(1000, 1))
    toks = [s.token for e in eps for s in e]
    assert "file:moved:Downloads>Documents/sub:.pdf" in toks and "copy@Code" in toks
    assert "web:stackoverflow.com:q-and-a" in toks


def test_idle_splits_episodes():
    rows = [focus(0, CODE, "Code"), ev(10, "idle", None, state="idle", idle_s=60),
            ev(500, "idle", None, state="active"), focus(501, CHROME, "Google Chrome")]
    assert len(tokenize(rows)) == 2


def test_mines_repeated_lookup_loop():
    pats = mine(tokenize(lookup_loop(0, 4)))
    assert pats, "should find the repeated sequence"
    top = pats[0]
    assert top.occurrences >= 3
    assert "web:stackoverflow.com:q-and-a" in top.tokens and "web:google.com:search" in top.tokens
    assert "stackoverflow.com" in top.describe()
    assert len(pats) == 1, [p.describe() for p in pats]  # rotations of one loop = one habit


def test_known_recipes_fire_on_old_way():
    kinds = {p.kind for p in known_recipes(tokenize(download_and_file(0, 2) + lookup_loop(2000, 3)))}
    assert {"download_then_file", "copy_between_apps"} <= kinds


def test_startup_routine_across_episodes():
    def opening(t0):
        return [focus(t0, CODE, "Code"), focus(t0 + 5, "com.apple.Terminal", "Terminal"),
                focus(t0 + 10, CHROME, "Google Chrome"),
                ev(t0 + 11, "browser_nav", CHROME, domain="github.com", page_type="home")]
    rows = opening(0) + [ev(100, "idle", None, state="idle", idle_s=60)] + opening(5000)
    assert any(p.kind == "startup_routine" for p in known_recipes(tokenize(rows)))


def test_quiet_on_normal_work():
    eps = tokenize(normal_work(0))
    assert mine(eps) == [] and known_recipes(eps) == []


def test_patterns_persist_after_raw_events_pruned(conn):
    state.start(conn, 60, now=0)
    from helm.schema import Event as E
    for r in lookup_loop(1, 4):
        record_event(conn, E(kind=r["kind"], ts=r["ts"], app=r["app"], data=json.loads(r["data"])))
    state.stop(conn, now=400)
    found = analyze_session(conn, 1)
    save_patterns(conn, 1, found, active_minutes=6.5, now=500)
    save_patterns(conn, 1, found, active_minutes=6.5, now=500)  # idempotent
    assert maintenance.prune(conn, 24, now=10 ** 6) > 0
    rows = list_patterns(conn)
    assert rows and rows[0]["total_occurrences"] >= 3 and rows[0]["est_minutes_per_week"] > 0
    assert conn.execute("SELECT COUNT(*) FROM pattern_sightings").fetchone()[0] == len(found)
    for r in conn.execute("SELECT tokens, description FROM patterns"):
        assert "/" not in r["tokens"].replace("/sub", "")  # no paths
