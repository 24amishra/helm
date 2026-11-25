"""Phase B: clicks, app categories, file-system audit."""
import json
import os
import time

from helm import agent_context, fs_audit, maintenance, state
from helm.capture import Probes, Sampler
from helm.cli import analyze_and_save
from helm.db import connect
from helm.privacy import NeverWatch
from helm.summary import summarize

from test_capture import CHROME, CODE, PW, FakeMac, events, run_ticks


def test_clicks_counted_per_app_and_dropped_when_unwatched(cfg, home):
    mac = FakeMac()
    pending = {"n": 0}
    def take():
        n, pending["n"] = pending["n"], 0
        return n
    s = Sampler(cfg.db_path, NeverWatch.load(home / "nw.yaml"),
                Probes(mac.snapshot, mac.chrome_tab, mac.window_title, clicks=take,
                       app_category=lambda b, p: {CODE: "developer-tools", CHROME: "browser"}.get(b)))
    with connect(cfg.db_path) as c:
        state.start(c, 15, now=0)
    run_ticks(s, 0, 10)
    pending["n"] = 7; run_ticks(s, 10, 11)          # 7 clicks in Code
    mac.app, mac.url = CHROME, "https://github.com"
    run_ticks(s, 11, 12)                             # switch flushes Code's clicks
    mac.app, pending["n"] = PW, 50                   # clicks inside Passwords...
    run_ticks(s, 12, 14)
    mac.app = CHROME
    run_ticks(s, 14, 15)                             # leaving Passwords: anything pending is discarded
    pending["n"] = 3
    run_ticks(s, 15, 40)                             # Chrome's 3 clicks flush on the timer
    with connect(cfg.db_path) as c:
        state.stop(c, now=40)
        summ = summarize(c, 1)
    clicks = {e[1]: e[2]["count"] for e in events(cfg, "clicks")}
    assert clicks == {CODE: 7, CHROME: 3}
    assert summ["total_clicks"] == 10
    apps = {a["app"]: a for a in summ["apps"]}
    assert apps["Code"]["category"] == "developer-tools" and apps["Google Chrome"]["category"] == "browser"
    assert "browser" in summ["categories"]


def make_tree(home):
    dl, desk, docs = home / "Downloads", home / "Desktop", home / "Documents"
    for d in (dl, desk, docs / "Invoices", docs / "School"):
        d.mkdir(parents=True, exist_ok=True)
    old = time.time() - 200 * 86400
    for i in range(90):
        p = dl / f"secret-report-{i}.pdf"
        p.write_bytes(b"x" * (20_000 + i))
        os.utime(p, (old, old))
    for i in range(12):
        (desk / f"Screenshot 2026-11-0{i % 9 + 1} at 10.{i:02d}.png").write_bytes(b"p")
    for i in range(6):
        (dl / f"App{i}.dmg").write_bytes(b"d")
    (dl / "notes (1).txt").write_text("x")
    for i in range(5):
        (docs / "Invoices" / f"inv-{i}.pdf").write_text("i")


def test_fs_audit_counts_without_file_names(home):
    make_tree(home)
    a = fs_audit.audit(home)
    dl, desk, docs = (a["roots"][r] for r in ("Downloads", "Desktop", "Documents"))
    assert dl["files"] == 97 and dl["installers"] == 6 and dl["age"][">90d"] == 90
    assert desk["screenshots"] == 12
    assert {s["name"]: s["files"] for s in docs["subfolders"]} == {"Invoices": 5}
    blob = json.dumps(a)
    assert "secret-report" not in blob and "Screenshot 2026" not in blob and "inv-0" not in blob
    view = fs_audit.cloud_view(a)
    assert "Invoices" not in json.dumps(view)                    # names stay local by default
    assert "Invoices" in json.dumps(fs_audit.cloud_view(a, share_folder_names=True))


def test_unreadable_folder_is_reported_not_fatal(home):
    (home / "Downloads").mkdir()
    os.chmod(home / "Downloads", 0)
    try:
        a = fs_audit.audit(home)
        assert a["roots"]["Downloads"] == {"unreadable": True}
        assert fs_audit.cloud_view(a)["Downloads"] == {"available": False}
    finally:
        os.chmod(home / "Downloads", 0o755)


def test_fs_findings_reach_agent_and_local_recs(conn, home):
    make_tree(home)
    state.start(conn, 15, now=1)
    fs_audit.save(conn, 1, fs_audit.audit(home))
    from test_agent_pipeline import record
    from test_patterns import lookup_loop
    record(conn, lookup_loop(2, 4))
    state.stop(conn, now=2000)
    analyze_and_save(conn, 1, share_folder_names=False)
    ctx = agent_context.build(conn, 1)
    assert {"fs:Downloads", "fs:Desktop"} <= ctx.refs
    assert ctx.summary["file_system"]["Downloads"]["files"] == 97
    recs = [json.loads(r[0]) for r in conn.execute("SELECT details FROM recommendations")]
    fs_rec = [r for r in recs if r["evidence_refs"][0].startswith("fs:")]
    assert fs_rec and "97 files" in fs_rec[0]["why_for_you"]
    assert any(r["evidence_refs"][0].startswith("pattern:") for r in recs)
    # full audit (with folder names) follows raw-event retention; the cloud view persists
    maintenance.prune(conn, 24, now=10 ** 10)
    assert fs_audit.load(conn, 1) is None
    assert agent_context.build(conn, 1).summary["file_system"]["Downloads"]["files"] == 97
